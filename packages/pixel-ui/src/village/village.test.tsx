import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CompanionState, ThemeMode } from "../types";
import {
  clampCamera,
  computeMaxZoom,
  computeMinZoom,
  createInitialAgentState,
  findNearestWalkableTile,
  findTilePath,
  getTileAt,
  isTileWalkable,
  loadStoredCamera,
  preferredLandmarkForState,
  renderVillageFrame,
  resolveVillageTimeOfDay,
  screenToWorld,
  SeraphVillageCanvas,
  stepVillageAgent,
  VILLAGE_CAMERA_STORAGE_KEY,
  VILLAGE_COLS,
  VILLAGE_FX_ANCHORS,
  VILLAGE_HEIGHT,
  VILLAGE_LANDMARKS,
  VILLAGE_MAP,
  VILLAGE_PALETTES,
  VILLAGE_ROWS,
  VILLAGE_TILE_SIZE,
  VILLAGE_WIDTH,
  VillageActivityKind,
  VillageLandmarkId,
  VillageTimeOfDay,
  zoomAboutPoint,
  type PixelRenderSurface,
} from "./index";

function createMockSurface(): { surface: PixelRenderSurface; drawCount: () => number; hasNaN: () => boolean } {
  let count = 0;
  let badCoord = false;
  const surface: PixelRenderSurface = {
    fillStyle: "#000000",
    globalAlpha: 1,
    imageSmoothingEnabled: true,
    fillRect: (x, y, w, h) => {
      count += 1;
      if (![x, y, w, h].every(Number.isFinite)) {
        badCoord = true;
      }
    },
    clearRect: (x, y, w, h) => {
      if (![x, y, w, h].every(Number.isFinite)) {
        badCoord = true;
      }
    },
  };
  return {
    surface,
    drawCount: () => count,
    hasNaN: () => badCoord,
  };
}

describe("Big Fantasy D Living RPG Village", () => {
  it("keeps every time-of-day palette strictly <= 32 unique hex colors", () => {
    for (const tod of Object.values(VillageTimeOfDay)) {
      const palette = VILLAGE_PALETTES[tod];
      expect(palette.colors.length).toBeGreaterThanOrEqual(16);
      expect(palette.colors.length).toBeLessThanOrEqual(32);
      for (const hex of palette.colors) {
        expect(hex).toMatch(/^#[0-9a-f]{6}$/);
      }
      expect(palette.outline).not.toBe("#000000");
    }
  });

  it("resolves vibrant time-of-day ramps cleanly for Paper, Night, System, and overrides", () => {
    expect(resolveVillageTimeOfDay(ThemeMode.Paper, 6)).toBe(VillageTimeOfDay.Dawn);
    expect(resolveVillageTimeOfDay(ThemeMode.Paper, 12)).toBe(VillageTimeOfDay.Day);
    expect(resolveVillageTimeOfDay(ThemeMode.Paper, 18)).toBe(VillageTimeOfDay.Dusk);
    expect(resolveVillageTimeOfDay(ThemeMode.Paper, 23)).toBe(VillageTimeOfDay.Day);
    expect(resolveVillageTimeOfDay(ThemeMode.Night, 12)).toBe(VillageTimeOfDay.Starlight);
    expect(resolveVillageTimeOfDay(ThemeMode.System, 12, true)).toBe(VillageTimeOfDay.Starlight);
    expect(resolveVillageTimeOfDay(ThemeMode.System, 12, false)).toBe(VillageTimeOfDay.Day);
    expect(resolveVillageTimeOfDay(ThemeMode.Night, 12, true, VillageTimeOfDay.Dawn)).toBe(VillageTimeOfDay.Dawn);
  });

  it("defines a 48x27 big world where all 9 landmarks have walkable, mutually reachable approaches", () => {
    expect(VILLAGE_ROWS).toBe(27);
    expect(VILLAGE_COLS).toBe(48);
    expect(VILLAGE_TILE_SIZE).toBe(24);
    expect(VILLAGE_WIDTH).toBe(1152);
    expect(VILLAGE_HEIGHT).toBe(648);
    expect(VILLAGE_MAP).toHaveLength(VILLAGE_ROWS);
    for (const row of VILLAGE_MAP) {
      expect(row).toHaveLength(VILLAGE_COLS);
    }
    expect(VILLAGE_LANDMARKS).toHaveLength(9);

    for (const lm of VILLAGE_LANDMARKS) {
      expect(isTileWalkable(lm.approach.col, lm.approach.row)).toBe(true);
    }
    for (let i = 0; i < VILLAGE_LANDMARKS.length; i += 1) {
      for (let j = i + 1; j < VILLAGE_LANDMARKS.length; j += 1) {
        const path = findTilePath(VILLAGE_LANDMARKS[i].approach, VILLAGE_LANDMARKS[j].approach);
        expect(path.length).toBeGreaterThan(0);
        expect(path[path.length - 1]).toEqual(VILLAGE_LANDMARKS[j].approach);
      }
    }
    expect(findTilePath({ col: 0, row: 0 }, VILLAGE_LANDMARKS[0].approach)).toEqual([]);
    expect(getTileAt(Number.NaN, 0)).toBeNull();
    expect(getTileAt(1.5, 1)).toBeNull();
    expect(findNearestWalkableTile(23, 10)).toEqual({ col: 23, row: 10 });
    expect(findNearestWalkableTile(0, 0)).toBeNull();

    // Every data-driven FX anchor stays strictly inside 1152×648 logical bounds.
    expect(VILLAGE_FX_ANCHORS.fountain.cx).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.fountain.cx).toBeLessThan(VILLAGE_WIDTH);
    expect(VILLAGE_FX_ANCHORS.fountain.cy).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.fountain.cy).toBeLessThan(VILLAGE_HEIGHT);
    expect(VILLAGE_FX_ANCHORS.campfire.cx).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.campfire.cx).toBeLessThan(VILLAGE_WIDTH);
    expect(VILLAGE_FX_ANCHORS.campfire.cy).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.campfire.cy).toBeLessThan(VILLAGE_HEIGHT);
    expect(VILLAGE_FX_ANCHORS.forgeChimney.x).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.forgeChimney.x).toBeLessThan(VILLAGE_WIDTH);
    expect(VILLAGE_FX_ANCHORS.forgeChimney.y).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.forgeChimney.y).toBeLessThan(VILLAGE_HEIGHT);
    expect(VILLAGE_FX_ANCHORS.guildAlert.x).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.guildAlert.x).toBeLessThan(VILLAGE_WIDTH);
    expect(VILLAGE_FX_ANCHORS.guildAlert.y).toBeGreaterThanOrEqual(0);
    expect(VILLAGE_FX_ANCHORS.guildAlert.y).toBeLessThan(VILLAGE_HEIGHT);
    for (const row of VILLAGE_FX_ANCHORS.streamRows) {
      expect(row.span).toBeGreaterThan(0);
      expect(row.xMin).toBeGreaterThanOrEqual(0);
      expect(row.xMin + row.span).toBeLessThanOrEqual(VILLAGE_WIDTH);
      expect(row.y).toBeGreaterThanOrEqual(0);
      expect(row.y + 1).toBeLessThan(VILLAGE_HEIGHT);
    }
    for (const seed of VILLAGE_FX_ANCHORS.ambientSeeds) {
      expect(seed.x).toBeGreaterThanOrEqual(0);
      expect(seed.y).toBeGreaterThanOrEqual(0);
      expect(seed.x + seed.dx).toBeLessThan(VILLAGE_WIDTH);
      expect(seed.y + seed.dy).toBeLessThan(VILLAGE_HEIGHT);
    }
  });

  it("enforces zero-letterbox camera invariants, fixed-point zoom, clamping, and corrupt storage fallback", () => {
    const viewports = [
      { w: 1024, h: 768 }, // 4:3
      { w: 1280, h: 800 }, // 16:10
      { w: 1920, h: 1080 }, // 16:9
      { w: 2560, h: 1080 }, // ultrawide
    ];
    for (const vp of viewports) {
      const zMin = computeMinZoom(vp.w, vp.h, VILLAGE_WIDTH, VILLAGE_HEIGHT);
      expect(VILLAGE_WIDTH * zMin).toBeGreaterThanOrEqual(vp.w - 0.01);
      expect(VILLAGE_HEIGHT * zMin).toBeGreaterThanOrEqual(vp.h - 0.01);
      expect(computeMaxZoom(zMin)).toBeGreaterThan(zMin);
    }

    const rect = { left: 0, top: 0, width: 1200, height: 800 };
    const start = clampCamera({ cx: 576, cy: 324, zoom: 1.8, follow: true }, rect.width, rect.height, VILLAGE_WIDTH, VILLAGE_HEIGHT);
    const before = screenToWorld(450, 300, rect, start);
    const zoomed = zoomAboutPoint(start, 2.5, 450, 300, rect, VILLAGE_WIDTH, VILLAGE_HEIGHT);
    const after = screenToWorld(450, 300, rect, zoomed);
    expect(after.x).toBeCloseTo(before.x, 1);
    expect(after.y).toBeCloseTo(before.y, 1);

    const oob = clampCamera({ cx: -9999, cy: 9999, zoom: 0.1, follow: false }, rect.width, rect.height, VILLAGE_WIDTH, VILLAGE_HEIGHT);
    expect(oob.zoom).toBeCloseTo(computeMinZoom(rect.width, rect.height, VILLAGE_WIDTH, VILLAGE_HEIGHT), 4);
    expect(oob.cx).toBeGreaterThanOrEqual(0);
    expect(oob.cy).toBeLessThanOrEqual(VILLAGE_HEIGHT);

    const origStorageDesc = Object.getOwnPropertyDescriptor(window, "localStorage");
    const store = new Map<string, string>();
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, String(v)); },
        removeItem: (k: string) => { store.delete(k); },
        clear: () => { store.clear(); },
        key: (i: number) => Array.from(store.keys())[i] ?? null,
        get length() { return store.size; },
      },
    });
    try {
      window.localStorage.setItem(VILLAGE_CAMERA_STORAGE_KEY, "{broken");
      const recovered = loadStoredCamera(1200, 800, 576, 324, VILLAGE_WIDTH, VILLAGE_HEIGHT);
      expect(Number.isFinite(recovered.zoom)).toBe(true);
      expect(recovered.follow).toBe(true);
    } finally {
      if (origStorageDesc) {
        Object.defineProperty(window, "localStorage", origStorageDesc);
      }
    }
  });

  it("maps real-state activities to Fantasy D landmarks and honors strollGoal only when idle", () => {
    expect(preferredLandmarkForState(CompanionState.Alert, 0, VillageActivityKind.ToolForge)).toBe(
      VillageLandmarkId.GuildBoard,
    );
    expect(preferredLandmarkForState(CompanionState.Idle, 1, VillageActivityKind.CoachHearth)).toBe(
      VillageLandmarkId.GuildBoard,
    );
    expect(preferredLandmarkForState(CompanionState.Thinking, 0, VillageActivityKind.ToolForge)).toBe(
      VillageLandmarkId.ForgeArmory,
    );
    expect(preferredLandmarkForState(CompanionState.Idle, 0, VillageActivityKind.MemoryArchive)).toBe(
      VillageLandmarkId.ArcaneLibrary,
    );
    expect(preferredLandmarkForState(CompanionState.Listening, 0, VillageActivityKind.CoachHearth)).toBe(
      VillageLandmarkId.SanctumFountain,
    );
    expect(preferredLandmarkForState(CompanionState.Idle, 0, VillageActivityKind.CoachHearth)).toBe(
      VillageLandmarkId.CampfireHearth,
    );
    expect(preferredLandmarkForState(CompanionState.Idle, 0, VillageActivityKind.None)).toBeNull();

    const start = createInitialAgentState(77);
    const goal = { col: 23, row: 22 }; // Lantern Gate approach
    const strolling = stepVillageAgent(start, CompanionState.Idle, 0, VillageActivityKind.None, goal);
    expect(strolling.moving).toBe(true);
    expect(strolling.path[strolling.path.length - 1]).toEqual(goal);

    const preempted = stepVillageAgent(
      strolling,
      CompanionState.Idle,
      0,
      VillageActivityKind.ToolForge,
      goal,
    );
    expect(preempted.targetLandmark).toBe(VillageLandmarkId.ForgeArmory);
  });

  it("steps Seraph deterministically toward state landmarks and wanders when Idle", () => {
    const startA = createInitialAgentState(12345);
    const startB = createInitialAgentState(12345);
    expect(stepVillageAgent(startA, CompanionState.Thinking)).toEqual(
      stepVillageAgent(startB, CompanionState.Thinking),
    );

    const thinking = stepVillageAgent(startA, CompanionState.Thinking);
    expect(thinking.targetLandmark).toBe(VillageLandmarkId.ArcaneLibrary);
    expect(thinking.moving).toBe(true);

    const alert = stepVillageAgent(startA, CompanionState.Alert);
    expect(alert.targetLandmark).toBe(VillageLandmarkId.GuildBoard);

    const approvals = stepVillageAgent(startA, CompanionState.Idle, 2);
    expect(approvals.targetLandmark).toBe(VillageLandmarkId.GuildBoard);

    let idleAgent = createInitialAgentState(98765);
    const visited = new Set<VillageLandmarkId>([idleAgent.targetLandmark]);
    for (let i = 0; i < 400; i += 1) {
      idleAgent = stepVillageAgent(idleAgent, CompanionState.Idle, 0);
      visited.add(idleAgent.targetLandmark);
    }
    expect(visited.size).toBeGreaterThanOrEqual(2);
  });

  it("renders all 4 palettes and all 5 companion states cleanly without NaN coords (FX + shadow)", () => {
    const agent = createInitialAgentState();
    for (const tod of Object.values(VillageTimeOfDay)) {
      for (const state of Object.values(CompanionState)) {
        const mock = createMockSurface();
        renderVillageFrame(mock.surface, {
          palette: VILLAGE_PALETTES[tod],
          timeOfDay: tod,
          agent,
          companionState: state,
          tick: 7,
          hoveredLandmark: VillageLandmarkId.ArcaneLibrary,
          pendingApprovals: state === CompanionState.Alert ? 1 : 0,
          rms: 0.4,
        });
        expect(mock.drawCount()).toBeGreaterThan(40);
        expect(mock.hasNaN()).toBe(false);
        expect(mock.surface.imageSmoothingEnabled).toBe(false);
      }
    }
  });

  it("renders 9 landmark hotspots, real Option C sprite img, camera controls, and pauses when hidden", () => {
    vi.useFakeTimers();
    const setIntervalSpy = vi.spyOn(window, "setInterval");
    const onSelect = vi.fn();
    const originalVisibility = Object.getOwnPropertyDescriptor(document, "visibilityState");
    try {
      const { rerender } = render(
        <SeraphVillageCanvas
          state={CompanionState.Idle}
          theme={ThemeMode.Paper}
          timeOfDayOverride={VillageTimeOfDay.Day}
          onSelectLandmark={onSelect}
        />,
      );
      expect(screen.getByTestId("seraph-village-world")).toHaveAttribute("data-time-of-day", "day");
      const sunlitSrc = screen.getByTestId("seraph-village-backdrop").getAttribute("src");
      expect(sunlitSrc).toBeTruthy();

      // Real Option C sprite img rendered (no crude ASCII blob canvas).
      const spriteImg = screen.getByTestId("seraph-village-sprite");
      expect(spriteImg.tagName).toBe("IMG");
      expect(spriteImg.getAttribute("src")).toBeTruthy();

      // 9 interactive landmark hotspots + camera control pill present.
      const hotspots = screen.getByTestId("seraph-village-world").querySelectorAll(".px-village-hotspot");
      expect(hotspots).toHaveLength(9);
      expect(screen.getByTestId("village-camera-controls")).toBeInTheDocument();
      expect(setIntervalSpy).toHaveBeenCalledTimes(1);

      fireEvent.mouseEnter(screen.getByRole("button", { name: /Arcane Library/i }));
      expect(screen.getByText(/Arcane Library · Open Memory/i)).toBeInTheDocument();

      rerender(
        <SeraphVillageCanvas
          state={CompanionState.Idle}
          theme={ThemeMode.Night}
          timeOfDayOverride={VillageTimeOfDay.Starlight}
          onSelectLandmark={onSelect}
        />,
      );
      const starlightSrc = screen.getByTestId("seraph-village-backdrop").getAttribute("src");
      expect(starlightSrc).toBeTruthy();
      expect(starlightSrc).not.toBe(sunlitSrc);

      fireEvent.click(screen.getByRole("button", { name: /Arcane Library/i }));
      expect(onSelect).toHaveBeenCalledWith(
        expect.objectContaining({ id: VillageLandmarkId.ArcaneLibrary }),
      );

      setIntervalSpy.mockClear();
      rerender(
        <SeraphVillageCanvas
          state={CompanionState.Idle}
          theme={ThemeMode.Paper}
          paused
          timeOfDayOverride={VillageTimeOfDay.Day}
          onSelectLandmark={onSelect}
        />,
      );
      expect(setIntervalSpy).not.toHaveBeenCalled();

      setIntervalSpy.mockClear();
      Object.defineProperty(document, "visibilityState", {
        configurable: true,
        get: () => "hidden",
      });
      act(() => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      rerender(
        <SeraphVillageCanvas
          state={CompanionState.Idle}
          theme={ThemeMode.Paper}
          paused={false}
          timeOfDayOverride={VillageTimeOfDay.Day}
          onSelectLandmark={onSelect}
        />,
      );
      expect(setIntervalSpy).not.toHaveBeenCalled();
    } finally {
      if (originalVisibility) {
        Object.defineProperty(document, "visibilityState", originalVisibility);
      } else {
        Object.defineProperty(document, "visibilityState", {
          configurable: true,
          get: () => "visible",
        });
      }
      setIntervalSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("keeps the 125ms interval alive without resetting across rapid rms updates", () => {
    vi.useFakeTimers();
    const setIntervalSpy = vi.spyOn(window, "setInterval");
    const clearIntervalSpy = vi.spyOn(window, "clearInterval");
    const getContextSpy = vi.spyOn(HTMLCanvasElement.prototype, "getContext");
    const mock = createMockSurface();
    getContextSpy.mockReturnValue(mock.surface as unknown as CanvasRenderingContext2D);
    const onSelect = vi.fn();

    try {
      const { rerender, unmount } = render(
        <SeraphVillageCanvas
          state={CompanionState.Listening}
          theme={ThemeMode.Paper}
          rms={0.1}
          timeOfDayOverride={VillageTimeOfDay.Day}
          onSelectLandmark={onSelect}
        />,
      );
      expect(setIntervalSpy).toHaveBeenCalledTimes(1);

      for (let i = 1; i <= 8; i += 1) {
        act(() => {
          vi.advanceTimersByTime(40);
          rerender(
            <SeraphVillageCanvas
              state={CompanionState.Listening}
              theme={ThemeMode.Paper}
              rms={(i % 5) * 0.2}
              timeOfDayOverride={VillageTimeOfDay.Day}
              onSelectLandmark={onSelect}
            />,
          );
        });
      }

      expect(setIntervalSpy).toHaveBeenCalledTimes(1);
      expect(clearIntervalSpy).not.toHaveBeenCalled();

      const drawsBeforeTick = mock.drawCount();
      act(() => {
        vi.advanceTimersByTime(125);
      });
      expect(mock.drawCount()).toBeGreaterThan(drawsBeforeTick);

      unmount();
      expect(clearIntervalSpy).toHaveBeenCalledTimes(1);
    } finally {
      getContextSpy.mockRestore();
      setIntervalSpy.mockRestore();
      clearIntervalSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("never starts the interval on mount under prefers-reduced-motion and clears active timer on hide", () => {
    vi.useFakeTimers();
    const setIntervalSpy = vi.spyOn(window, "setInterval");
    const clearIntervalSpy = vi.spyOn(window, "clearInterval");
    const originalMatchMedia = window.matchMedia;
    const originalVisibility = Object.getOwnPropertyDescriptor(document, "visibilityState");

    try {
      window.matchMedia = vi.fn().mockImplementation((query: string) => ({
        matches: query.includes("prefers-reduced-motion"),
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      }));

      const { unmount: unmountReduced } = render(
        <SeraphVillageCanvas
          state={CompanionState.Idle}
          theme={ThemeMode.Paper}
          timeOfDayOverride={VillageTimeOfDay.Day}
          onSelectLandmark={vi.fn()}
        />,
      );
      expect(setIntervalSpy).not.toHaveBeenCalled();
      unmountReduced();

      window.matchMedia = vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      }));
      Object.defineProperty(document, "visibilityState", {
        configurable: true,
        get: () => "visible",
      });
      render(
        <SeraphVillageCanvas
          state={CompanionState.Idle}
          theme={ThemeMode.Paper}
          timeOfDayOverride={VillageTimeOfDay.Day}
          onSelectLandmark={vi.fn()}
        />,
      );
      expect(setIntervalSpy).toHaveBeenCalledTimes(1);
      clearIntervalSpy.mockClear();

      Object.defineProperty(document, "visibilityState", {
        configurable: true,
        get: () => "hidden",
      });
      act(() => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      expect(clearIntervalSpy).toHaveBeenCalledTimes(1);
    } finally {
      window.matchMedia = originalMatchMedia;
      if (originalVisibility) {
        Object.defineProperty(document, "visibilityState", originalVisibility);
      } else {
        Object.defineProperty(document, "visibilityState", {
          configurable: true,
          get: () => "visible",
        });
      }
      setIntervalSpy.mockRestore();
      clearIntervalSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it("walks back onto the exact approach tile when state targets the current tile mid-step", () => {
    const fountain = VILLAGE_LANDMARKS.find((lm) => lm.id === VillageLandmarkId.SanctumFountain)!;
    const originX = fountain.approach.col * VILLAGE_TILE_SIZE;
    const originY = fountain.approach.row * VILLAGE_TILE_SIZE;
    let agent = {
      ...createInitialAgentState(123),
      tile: fountain.approach,
      pxX: originX - 15,
      pxY: originY,
      targetLandmark: VillageLandmarkId.CampfireHearth,
      path: [{ col: fountain.approach.col - 1, row: fountain.approach.row }],
      moving: true,
    };

    agent = stepVillageAgent(agent, CompanionState.Listening, 0);
    expect(agent.targetLandmark).toBe(VillageLandmarkId.SanctumFountain);
    expect(agent.moving).toBe(true);

    for (let i = 0; i < 12 && agent.moving; i += 1) {
      agent = stepVillageAgent(agent, CompanionState.Listening, 0);
    }
    expect(agent.moving).toBe(false);
    expect(agent.pxX).toBe(originX);
    expect(agent.pxY).toBe(originY);
  });

  it("disambiguates drag-to-pan (>6px) from click-to-stroll (<6px), respects paused, and supports Follow toggle", () => {
    const { rerender } = render(
      <SeraphVillageCanvas
        state={CompanionState.Idle}
        theme={ThemeMode.Paper}
        paused
        allowClickToStroll
        timeOfDayOverride={VillageTimeOfDay.Day}
        onSelectLandmark={vi.fn()}
      />,
    );
    const backdrop = screen.getByTestId("seraph-village-world").querySelector(".px-world-backdrop") as HTMLElement;
    vi.spyOn(backdrop, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 1200,
      bottom: 720,
      width: 1200,
      height: 720,
      toJSON: () => ({}),
    });

    // Ignored when paused.
    fireEvent.pointerDown(backdrop, { pointerId: 9, button: 0, clientX: 620, clientY: 380 });
    fireEvent.pointerUp(backdrop, { pointerId: 9, clientX: 620, clientY: 380 });
    expect(screen.getByTestId("seraph-village-caption")).not.toHaveTextContent("Strolling across the glade");

    rerender(
      <SeraphVillageCanvas
        state={CompanionState.Idle}
        theme={ThemeMode.Paper}
        paused={false}
        allowClickToStroll
        timeOfDayOverride={VillageTimeOfDay.Day}
        onSelectLandmark={vi.fn()}
      />,
    );

    const followBtn = screen.getByRole("button", { name: "Follow Seraph" });
    expect(followBtn).toHaveAttribute("aria-pressed", "true");

    // Drag > 6px pans and disables Follow without strolling.
    fireEvent.pointerDown(backdrop, { pointerId: 1, button: 0, clientX: 600, clientY: 360 });
    fireEvent.pointerMove(backdrop, { pointerId: 1, clientX: 520, clientY: 340 });
    fireEvent.pointerUp(backdrop, { pointerId: 1, clientX: 520, clientY: 340 });
    expect(followBtn).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByTestId("seraph-village-caption")).not.toHaveTextContent("Strolling across the glade");

    // Re-enable Follow.
    fireEvent.click(followBtn);
    expect(followBtn).toHaveAttribute("aria-pressed", "true");

    // Short click (<6px) triggers stroll cleanly.
    fireEvent.pointerDown(backdrop, { pointerId: 2, button: 0, clientX: 620, clientY: 380 });
    fireEvent.pointerUp(backdrop, { pointerId: 2, clientX: 621, clientY: 381 });
    expect(screen.getByTestId("seraph-village-caption")).toHaveTextContent("Strolling across the glade");
  });
});
