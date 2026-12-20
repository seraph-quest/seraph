import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { PIXEL_SPRITE_FRAMES, PIXEL_VILLAGE_BACKDROPS, PIXEL_WALK_FRAMES } from "../assets";
import { CompanionState, ThemeMode } from "../types";
import {
  clampCamera,
  computeCameraTransform,
  computeMaxZoom,
  computeMinZoom,
  defaultCameraForViewport,
  fitWorldCamera,
  loadStoredCamera,
  saveStoredCamera,
  screenToWorld,
  zoomAboutPoint,
  type VillageCameraState,
} from "./camera";
import { VILLAGE_LANDMARKS } from "./map";
import { resolveVillageTimeOfDay, VILLAGE_PALETTES } from "./palettes";
import {
  createInitialAgentState,
  findNearestWalkableTile,
  preferredLandmarkForState,
  stepVillageAgent,
} from "./pathfinding";
import { getVillageCaption, renderVillageFrame } from "./renderer";
import { getOrBuildTerrainCanvas } from "./terrainCache";
import {
  GLADE_RECT,
  VILLAGE_COLS,
  VILLAGE_HEIGHT,
  VILLAGE_ROWS,
  VILLAGE_TILE_SIZE,
  VILLAGE_WIDTH,
  VillageActivityKind,
  VillageCanvasVariant,
  VillageFacing,
  VillageTimeOfDay,
  VillageZoomMode,
  type PixelRenderSurface,
  type VillageAgentState,
  type VillageLandmark,
  type VillageLandmarkId,
  type VillagePoint,
} from "./types";

export interface SeraphVillageCanvasProps {
  state: CompanionState;
  theme: ThemeMode;
  rms?: number;
  paused?: boolean;
  pendingApprovals?: number;
  activityKind?: VillageActivityKind;
  timeOfDayOverride?: VillageTimeOfDay;
  variant?: VillageCanvasVariant;
  zoomMode?: VillageZoomMode;
  showCaption?: boolean;
  showCameraControls?: boolean;
  onCaptionChange?: (caption: string) => void;
  interactive?: boolean;
  allowClickToStroll?: boolean;
  onSelectLandmark: (landmark: VillageLandmark) => void;
  className?: string;
}

const VILLAGE_TICK_MS = 125;
const DRAG_THRESHOLD_PX = 6;
const SERAPH_SPRITE_PX = 52;
const WHEEL_ZOOM_SENSITIVITY = 0.0025;
const MAX_WHEEL_ZOOM_FACTOR = 1.25;
const BUTTON_ZOOM_STEP = 1.25;

function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return false;
    }
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  });

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const query = window.matchMedia("(prefers-reduced-motion: reduce)");
    setReduced(query.matches);
    const onChange = (event: MediaQueryListEvent) => setReduced(event.matches);
    query.addEventListener?.("change", onChange);
    return () => query.removeEventListener?.("change", onChange);
  }, []);

  return reduced;
}

function usePrefersDarkScheme(): boolean {
  const [prefersDark, setPrefersDark] = useState(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return false;
    }
    return window.matchMedia("(prefers-color-scheme: dark)").matches;
  });

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const query = window.matchMedia("(prefers-color-scheme: dark)");
    setPrefersDark(query.matches);
    const onChange = (event: MediaQueryListEvent) => setPrefersDark(event.matches);
    query.addEventListener?.("change", onChange);
    return () => query.removeEventListener?.("change", onChange);
  }, []);

  return prefersDark;
}

function useDocumentVisible(): boolean {
  const [visible, setVisible] = useState(
    () => (typeof document === "undefined" ? true : document.visibilityState !== "hidden"),
  );

  useEffect(() => {
    if (typeof document === "undefined") {
      return;
    }
    const onVisibilityChange = () => {
      setVisible(document.visibilityState !== "hidden");
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, []);

  return visible;
}

function spriteSrcForAgent(
  agent: VillageAgentState,
  companionState: CompanionState,
  tick: number,
  pendingApprovals: number,
): string {
  if (agent.moving) {
    const frames =
      agent.facing === VillageFacing.Left ? PIXEL_WALK_FRAMES.left : PIXEL_WALK_FRAMES.right;
    return frames[Math.floor(agent.walkPhase / 2) % frames.length];
  }
  if (pendingApprovals > 0 || companionState === CompanionState.Alert) {
    return PIXEL_SPRITE_FRAMES.alert[Math.floor(tick / 4) % PIXEL_SPRITE_FRAMES.alert.length];
  }
  if (companionState === CompanionState.Listening) {
    return PIXEL_SPRITE_FRAMES.listening[Math.floor(tick / 3) % PIXEL_SPRITE_FRAMES.listening.length];
  }
  if (companionState === CompanionState.Thinking) {
    return PIXEL_SPRITE_FRAMES.thinking[Math.floor(tick / 4) % PIXEL_SPRITE_FRAMES.thinking.length];
  }
  if (companionState === CompanionState.Speaking) {
    return PIXEL_SPRITE_FRAMES.speaking[Math.floor(tick / 2) % PIXEL_SPRITE_FRAMES.speaking.length];
  }
  return PIXEL_SPRITE_FRAMES.idle[Math.floor(tick / 6) % PIXEL_SPRITE_FRAMES.idle.length];
}

interface PointerDragState {
  pointerId: number;
  startX: number;
  startY: number;
  lastX: number;
  lastY: number;
  moved: boolean;
}

export function SeraphVillageCanvas({
  state,
  theme,
  rms = 0,
  paused = false,
  pendingApprovals = 0,
  activityKind = VillageActivityKind.None,
  timeOfDayOverride,
  variant = VillageCanvasVariant.Fullscreen,
  zoomMode = VillageZoomMode.Wide,
  showCaption = true,
  showCameraControls = true,
  onCaptionChange,
  interactive = true,
  allowClickToStroll = false,
  onSelectLandmark,
  className = "",
}: SeraphVillageCanvasProps) {
  const stageBoxRef = useRef<HTMLDivElement | null>(null);
  const terrainCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const agentRef = useRef<VillageAgentState>(createInitialAgentState());
  const strollGoalRef = useRef<VillagePoint | null>(null);
  const tickRef = useRef<number>(0);
  const dragRef = useRef<PointerDragState | null>(null);
  const activePointersRef = useRef<Map<number, { x: number; y: number }>>(new Map());
  const pinchDistRef = useRef<number | null>(null);

  const [hoveredLandmark, setHoveredLandmark] = useState<VillageLandmarkId | null>(null);
  const [agentSnap, setAgentSnap] = useState<VillageAgentState>(() => agentRef.current);
  const [spriteTick, setSpriteTick] = useState<number>(0);
  const [isDragging, setIsDragging] = useState<boolean>(false);
  const [viewport, setViewport] = useState<{ w: number; h: number }>({ w: 1200, h: 720 });
  const [camera, setCamera] = useState<VillageCameraState>(() =>
    loadStoredCamera(
      1200,
      720,
      agentRef.current.pxX + VILLAGE_TILE_SIZE / 2,
      agentRef.current.pxY + VILLAGE_TILE_SIZE / 2,
      VILLAGE_WIDTH,
      VILLAGE_HEIGHT,
    ),
  );
  const cameraRef = useRef<VillageCameraState>(camera);
  cameraRef.current = camera;
  const viewportRef = useRef(viewport);
  viewportRef.current = viewport;

  const [caption, setCaption] = useState<string>(() =>
    getVillageCaption(agentRef.current, null, state, pendingApprovals, activityKind),
  );

  const reducedMotion = useReducedMotion();
  const prefersDark = usePrefersDarkScheme();
  const documentVisible = useDocumentVisible();
  const effectivelyPaused = paused || !documentVisible || reducedMotion;

  const hour = new Date().getHours();
  const timeOfDay = useMemo(
    () => resolveVillageTimeOfDay(theme, hour, prefersDark, timeOfDayOverride),
    [hour, prefersDark, theme, timeOfDayOverride],
  );
  const palette = VILLAGE_PALETTES[timeOfDay];
  const backdropSrc =
    timeOfDay === VillageTimeOfDay.Starlight
      ? PIXEL_VILLAGE_BACKDROPS.starlight
      : PIXEL_VILLAGE_BACKDROPS.sunlit;

  const latestRef = useRef({
    activityKind,
    hoveredLandmark,
    palette,
    pendingApprovals,
    rms,
    state,
    timeOfDay,
  });
  latestRef.current = {
    activityKind,
    hoveredLandmark,
    palette,
    pendingApprovals,
    rms,
    state,
    timeOfDay,
  };

  const commitCamera = useCallback((next: VillageCameraState, persist = true) => {
    const vp = viewportRef.current;
    const clamped = clampCamera(next, vp.w, vp.h, VILLAGE_WIDTH, VILLAGE_HEIGHT);
    cameraRef.current = clamped;
    setCamera(clamped);
    if (persist) {
      saveStoredCamera(clamped);
    }
  }, []);

  // Measure full-bleed viewport & keep camera clamped with zero letterboxing.
  useEffect(() => {
    const el = stageBoxRef.current;
    if (!el) return;
    const applySize = (w: number, h: number) => {
      if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return;
      viewportRef.current = { w, h };
      setViewport({ w, h });
      const clamped = clampCamera(cameraRef.current, w, h, VILLAGE_WIDTH, VILLAGE_HEIGHT);
      cameraRef.current = clamped;
      setCamera(clamped);
    };
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      applySize(rect.width, rect.height);
    }
    if (typeof ResizeObserver === "undefined") {
      return;
    }
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      applySize(entry.contentRect.width, entry.contentRect.height);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Blit cached Theme D2 outer terrain canvas only when time-of-day changes.
  useEffect(() => {
    const target = terrainCanvasRef.current;
    if (!target) return;
    const cached = getOrBuildTerrainCanvas(timeOfDay);
    if (!cached) return;
    let ctx: CanvasRenderingContext2D | null = null;
    try {
      ctx = target.getContext("2d");
    } catch {
      return;
    }
    if (!ctx) return;
    ctx.imageSmoothingEnabled = false;
    ctx.clearRect(0, 0, VILLAGE_WIDTH, VILLAGE_HEIGHT);
    if (typeof ctx.drawImage === "function") {
      ctx.drawImage(cached, 0, 0);
    }
  }, [timeOfDay]);

  const drawCurrentFrame = (overrideHover?: VillageLandmarkId | null) => {
    const canvas = canvasRef.current;
    if (!canvas) {
      return;
    }
    let rawCtx: CanvasRenderingContext2D | null = null;
    try {
      rawCtx = canvas.getContext("2d");
    } catch {
      return;
    }
    if (!rawCtx) {
      return;
    }
    const latest = latestRef.current;
    const clampedRms = Number.isFinite(latest.rms) ? Math.min(1, Math.max(0, latest.rms)) : 0;
    renderVillageFrame(rawCtx as unknown as PixelRenderSurface, {
      palette: latest.palette,
      timeOfDay: latest.timeOfDay,
      agent: agentRef.current,
      companionState: latest.state,
      activityKind: latest.activityKind,
      tick: tickRef.current,
      hoveredLandmark: overrideHover !== undefined ? overrideHover : latest.hoveredLandmark,
      pendingApprovals: latest.pendingApprovals,
      rms: clampedRms,
    });
  };

  // Clear hover reticle whenever hotspots become non-interactive.
  useEffect(() => {
    if (!interactive && hoveredLandmark !== null) {
      setHoveredLandmark(null);
    }
  }, [hoveredLandmark, interactive]);

  // Clear manual stroll goal immediately when real state takes over.
  useEffect(() => {
    if (preferredLandmarkForState(state, pendingApprovals, activityKind) !== null) {
      strollGoalRef.current = null;
    }
  }, [activityKind, pendingApprovals, state]);

  // Notify parent whenever caption changes.
  useEffect(() => {
    onCaptionChange?.(caption);
  }, [caption, onCaptionChange]);

  // Render immediately on any visual prop change (even when paused / reduced-motion).
  useEffect(() => {
    drawCurrentFrame();
    setCaption(
      getVillageCaption(
        agentRef.current,
        hoveredLandmark,
        state,
        pendingApprovals,
        activityKind,
        strollGoalRef.current !== null,
      ),
    );
  }, [activityKind, hoveredLandmark, palette, pendingApprovals, rms, state, timeOfDay]);

  // Hard idle pause: interval only runs when visible, unpaused, and motion allowed.
  useEffect(() => {
    if (effectivelyPaused || typeof window === "undefined") {
      return;
    }
    const timer = window.setInterval(() => {
      const latest = latestRef.current;
      tickRef.current = (tickRef.current + 1) % 10_080;
      const prev = agentRef.current;
      const preferred = preferredLandmarkForState(
        latest.state,
        latest.pendingApprovals,
        latest.activityKind,
      );
      if (preferred !== null) {
        strollGoalRef.current = null;
      }
      const next = stepVillageAgent(
        prev,
        latest.state,
        latest.pendingApprovals,
        latest.activityKind,
        strollGoalRef.current,
      );
      if (
        strollGoalRef.current !== null
        && !next.moving
        && next.tile.col === strollGoalRef.current.col
        && next.tile.row === strollGoalRef.current.row
        && next.dwellTicks <= 0
      ) {
        strollGoalRef.current = null;
      }
      agentRef.current = next;
      setAgentSnap(next);
      setSpriteTick(tickRef.current);

      if (cameraRef.current.follow) {
        const vp = viewportRef.current;
        const centered = clampCamera(
          {
            ...cameraRef.current,
            cx: next.pxX + VILLAGE_TILE_SIZE / 2,
            cy: next.pxY + VILLAGE_TILE_SIZE / 2,
          },
          vp.w,
          vp.h,
          VILLAGE_WIDTH,
          VILLAGE_HEIGHT,
        );
        cameraRef.current = centered;
        setCamera(centered);
      }

      drawCurrentFrame();
      if (next.targetLandmark !== prev.targetLandmark || next.moving !== prev.moving) {
        setCaption(
          getVillageCaption(
            next,
            latest.hoveredLandmark,
            latest.state,
            latest.pendingApprovals,
            latest.activityKind,
            strollGoalRef.current !== null,
          ),
        );
      }
    }, VILLAGE_TICK_MS);
    return () => window.clearInterval(timer);
  }, [effectivelyPaused]);

  // Smooth mouse wheel & trackpad pinch zoom-about-pointer (non-passive listener).
  useEffect(() => {
    const el = stageBoxRef.current;
    if (!el || !interactive) return;
    const onWheel = (event: WheelEvent) => {
      if (Math.abs(event.deltaY) < 0.01) return;
      event.preventDefault();
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const clampedDelta = Math.max(-120, Math.min(120, event.deltaY));
      const factor = Math.min(
        MAX_WHEEL_ZOOM_FACTOR,
        Math.max(1 / MAX_WHEEL_ZOOM_FACTOR, Math.exp(-clampedDelta * WHEEL_ZOOM_SENSITIVITY)),
      );
      const next = zoomAboutPoint(
        cameraRef.current,
        cameraRef.current.zoom * factor,
        event.clientX,
        event.clientY,
        rect,
        VILLAGE_WIDTH,
        VILLAGE_HEIGHT,
      );
      commitCamera(next, true);
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [commitCamera, interactive]);

  const tryClickToStroll = (clientX: number, clientY: number) => {
    if (!allowClickToStroll || !interactive || effectivelyPaused) {
      return;
    }
    const el = stageBoxRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const worldPt = screenToWorld(clientX, clientY, rect, cameraRef.current);
    const col = worldPt.x / VILLAGE_TILE_SIZE;
    const row = worldPt.y / VILLAGE_TILE_SIZE;
    const goal = findNearestWalkableTile(col, row);
    if (!goal) return;
    if (
      preferredLandmarkForState(
        latestRef.current.state,
        latestRef.current.pendingApprovals,
        latestRef.current.activityKind,
      ) !== null
    ) {
      return;
    }
    strollGoalRef.current = goal;
    const next = stepVillageAgent(
      agentRef.current,
      latestRef.current.state,
      latestRef.current.pendingApprovals,
      latestRef.current.activityKind,
      goal,
    );
    agentRef.current = next;
    setAgentSnap(next);
    setCaption(
      getVillageCaption(
        next,
        latestRef.current.hoveredLandmark,
        latestRef.current.state,
        latestRef.current.pendingApprovals,
        latestRef.current.activityKind,
        true,
      ),
    );
    drawCurrentFrame();
  };

  const releaseCaptureSafely = (el: HTMLElement, pointerId: number) => {
    try {
      if (el.hasPointerCapture?.(pointerId)) {
        el.releasePointerCapture?.(pointerId);
      }
    } catch {
      // Ignore already-released pointer capture.
    }
  };

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!interactive) return;
    const target = event.target as HTMLElement | null;
    if (target?.closest(".px-village-hotspot") || target?.closest(".px-camera-pill")) {
      return;
    }
    activePointersRef.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (activePointersRef.current.size === 2) {
      const pts = Array.from(activePointersRef.current.values());
      pinchDistRef.current = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
      if (dragRef.current) {
        releaseCaptureSafely(event.currentTarget, dragRef.current.pointerId);
        dragRef.current = null;
      }
      setIsDragging(false);
      return;
    }
    if (event.button !== 0 && event.pointerType === "mouse") {
      return;
    }
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      lastX: event.clientX,
      lastY: event.clientY,
      moved: false,
    };
    event.currentTarget.setPointerCapture?.(event.pointerId);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!interactive) return;
    if (activePointersRef.current.has(event.pointerId)) {
      activePointersRef.current.set(event.pointerId, { x: event.clientX, y: event.clientY });
    }
    if (activePointersRef.current.size === 2) {
      const el = stageBoxRef.current;
      if (!el) return;
      const pts = Array.from(activePointersRef.current.values());
      const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
      const midX = (pts[0].x + pts[1].x) / 2;
      const midY = (pts[0].y + pts[1].y) / 2;
      if (pinchDistRef.current && pinchDistRef.current > 0 && dist > 0) {
        const rect = el.getBoundingClientRect();
        const scaleRatio = dist / pinchDistRef.current;
        const next = zoomAboutPoint(
          { ...cameraRef.current, follow: false },
          cameraRef.current.zoom * scaleRatio,
          midX,
          midY,
          rect,
          VILLAGE_WIDTH,
          VILLAGE_HEIGHT,
        );
        commitCamera(next, false);
      }
      pinchDistRef.current = dist;
      return;
    }

    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const totalDist = Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY);
    if (!drag.moved && totalDist < DRAG_THRESHOLD_PX) {
      return;
    }
    drag.moved = true;
    setIsDragging(true);
    const dx = event.clientX - drag.lastX;
    const dy = event.clientY - drag.lastY;
    drag.lastX = event.clientX;
    drag.lastY = event.clientY;
    const cur = cameraRef.current;
    commitCamera(
      {
        cx: cur.cx - dx / cur.zoom,
        cy: cur.cy - dy / cur.zoom,
        zoom: cur.zoom,
        follow: false,
      },
      false,
    );
  };

  const handlePointerUpOrCancel = (event: ReactPointerEvent<HTMLDivElement>) => {
    const hadPinch = pinchDistRef.current !== null;
    activePointersRef.current.delete(event.pointerId);
    if (activePointersRef.current.size < 2) {
      pinchDistRef.current = null;
      if (hadPinch) {
        saveStoredCamera(cameraRef.current);
      }
    }
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    dragRef.current = null;
    setIsDragging(false);
    releaseCaptureSafely(event.currentTarget, event.pointerId);
    if (drag.moved) {
      saveStoredCamera(cameraRef.current);
    } else if (event.type === "pointerup") {
      tryClickToStroll(event.clientX, event.clientY);
    }
  };

  const zoomBy = (factor: number) => {
    const cur = cameraRef.current;
    commitCamera({ ...cur, zoom: cur.zoom * factor }, true);
  };

  const resetCamera = () => {
    const vp = viewportRef.current;
    const next = defaultCameraForViewport(
      vp.w,
      vp.h,
      agentRef.current.pxX + VILLAGE_TILE_SIZE / 2,
      agentRef.current.pxY + VILLAGE_TILE_SIZE / 2,
      VILLAGE_WIDTH,
      VILLAGE_HEIGHT,
    );
    commitCamera(next, true);
  };

  const fitCamera = () => {
    const vp = viewportRef.current;
    commitCamera(fitWorldCamera(vp.w, vp.h, VILLAGE_WIDTH, VILLAGE_HEIGHT), true);
  };

  const toggleFollow = () => {
    const cur = cameraRef.current;
    const nextFollow = !cur.follow;
    commitCamera(
      nextFollow
        ? {
            ...cur,
            follow: true,
            cx: agentRef.current.pxX + VILLAGE_TILE_SIZE / 2,
            cy: agentRef.current.pxY + VILLAGE_TILE_SIZE / 2,
          }
        : { ...cur, follow: false },
      true,
    );
  };

  const handleStageKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (!interactive) return;
    if (event.key === "+" || event.key === "=") {
      event.preventDefault();
      zoomBy(BUTTON_ZOOM_STEP);
    } else if (event.key === "-") {
      event.preventDefault();
      zoomBy(1 / BUTTON_ZOOM_STEP);
    } else if (event.key === "0") {
      event.preventDefault();
      resetCamera();
    } else if (event.key.toLowerCase() === "f") {
      event.preventDefault();
      toggleFollow();
    }
  };

  const { tx, ty, scale } = computeCameraTransform(camera, viewport.w, viewport.h);
  const zMin = computeMinZoom(viewport.w, viewport.h, VILLAGE_WIDTH, VILLAGE_HEIGHT);
  const zMax = computeMaxZoom(zMin);
  const zoomPercent = Math.round(camera.zoom * 100);
  const seraphSpriteSrc = spriteSrcForAgent(agentSnap, state, spriteTick, pendingApprovals);
  const seraphLift =
    (state === CompanionState.Listening || state === CompanionState.Speaking) && rms > 0.25
      ? -2
      : 0;
  const spriteStyle: CSSProperties = {
    left: `${agentSnap.pxX + VILLAGE_TILE_SIZE / 2 - SERAPH_SPRITE_PX / 2}px`,
    top: `${agentSnap.pxY + VILLAGE_TILE_SIZE - SERAPH_SPRITE_PX + seraphLift}px`,
    width: `${SERAPH_SPRITE_PX}px`,
    height: `${SERAPH_SPRITE_PX}px`,
  };

  const worldTransformStyle: CSSProperties = {
    width: `${VILLAGE_WIDTH}px`,
    height: `${VILLAGE_HEIGHT}px`,
    transform: `translate3d(${tx}px, ${ty}px, 0) scale(${scale})`,
    transformOrigin: "0 0",
  };

  return (
    <div
      className={`px-village-stage px-village-stage--${variant} ${className}`.trim()}
      data-testid="seraph-village-world"
      data-time-of-day={timeOfDay}
      data-variant={variant}
      data-zoom-mode={zoomMode}
      style={{ backgroundColor: palette.leafDark }}
    >
      <div
        ref={stageBoxRef}
        className={`px-world-backdrop${interactive ? " px-world-backdrop--pannable" : ""}${isDragging ? " px-world-backdrop--dragging" : ""}`}
        tabIndex={interactive ? 0 : -1}
        aria-label="Seraph interactive village map"
        onKeyDown={handleStageKeyDown}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUpOrCancel}
        onPointerCancel={handlePointerUpOrCancel}
        onLostPointerCapture={handlePointerUpOrCancel}
      >
        <div className="px-world-transform-layer" style={worldTransformStyle}>
          <canvas
            ref={terrainCanvasRef}
            width={VILLAGE_WIDTH}
            height={VILLAGE_HEIGHT}
            className="px-village-terrain-canvas"
            aria-hidden="true"
          />
          <img
            src={backdropSrc}
            alt=""
            className="px-village-backdrop"
            data-testid="seraph-village-backdrop"
            draggable={false}
            style={{
              left: `${GLADE_RECT.x}px`,
              top: `${GLADE_RECT.y}px`,
              width: `${GLADE_RECT.w}px`,
              height: `${GLADE_RECT.h}px`,
            }}
          />
          <canvas
            ref={canvasRef}
            width={VILLAGE_WIDTH}
            height={VILLAGE_HEIGHT}
            className="px-village-canvas"
            aria-hidden="true"
          />
          <img
            src={seraphSpriteSrc}
            alt="Seraph"
            data-testid="seraph-village-sprite"
            className={`px-village-seraph-sprite${agentSnap.moving ? " px-village-seraph-sprite--walking" : ""}`}
            style={spriteStyle}
            draggable={false}
          />
          <div
            className={`px-village-hotspots${interactive ? "" : " px-village-hotspots--inert"}`}
            aria-hidden={interactive ? undefined : true}
          >
            {VILLAGE_LANDMARKS.map((lm) => (
              <button
                key={lm.id}
                type="button"
                className="px-village-hotspot"
                aria-label={`${lm.label} — ${lm.hint}`}
                title={`${lm.label} — ${lm.hint}`}
                data-landmark={lm.id}
                tabIndex={interactive ? 0 : -1}
                style={{
                  left: `${(lm.bounds.col / VILLAGE_COLS) * 100}%`,
                  top: `${(lm.bounds.row / VILLAGE_ROWS) * 100}%`,
                  width: `${(lm.bounds.w / VILLAGE_COLS) * 100}%`,
                  height: `${(lm.bounds.h / VILLAGE_ROWS) * 100}%`,
                }}
                onMouseEnter={() => {
                  if (interactive) setHoveredLandmark(lm.id);
                }}
                onMouseLeave={() => setHoveredLandmark((prev) => (prev === lm.id ? null : prev))}
                onFocus={() => {
                  if (interactive) setHoveredLandmark(lm.id);
                }}
                onBlur={() => setHoveredLandmark((prev) => (prev === lm.id ? null : prev))}
                onClick={() => {
                  if (interactive) onSelectLandmark(lm);
                }}
              >
                {interactive && hoveredLandmark === lm.id ? (
                  <span
                    className={`px-village-hotspot-tip${lm.bounds.row < 2.5 ? " px-village-hotspot-tip--below" : ""}`}
                    aria-hidden="true"
                  >
                    {lm.label} · {lm.hint}
                  </span>
                ) : null}
              </button>
            ))}
          </div>
        </div>
      </div>

      {showCameraControls && variant === VillageCanvasVariant.Fullscreen ? (
        <div
          className="px-camera-pill"
          data-testid="village-camera-controls"
          role="group"
          aria-label="Village camera controls"
        >
          <button
            type="button"
            className="px-camera-btn"
            aria-label="Zoom out"
            title="Zoom out (-)"
            disabled={camera.zoom <= zMin + 0.005}
            onClick={() => zoomBy(1 / BUTTON_ZOOM_STEP)}
          >
            −
          </button>
          <button
            type="button"
            className="px-camera-btn px-camera-btn--readout"
            aria-label={`Reset zoom (currently ${zoomPercent}%)`}
            title="Reset zoom & center on Seraph (0)"
            onClick={resetCamera}
          >
            {zoomPercent}%
          </button>
          <button
            type="button"
            className="px-camera-btn"
            aria-label="Zoom in"
            title="Zoom in (+)"
            disabled={camera.zoom >= zMax - 0.005}
            onClick={() => zoomBy(BUTTON_ZOOM_STEP)}
          >
            +
          </button>
          <button
            type="button"
            className={`px-camera-btn${camera.follow ? " px-camera-btn--active" : ""}`}
            aria-pressed={camera.follow}
            aria-label="Follow Seraph"
            title="Follow Seraph as they stroll (F)"
            onClick={toggleFollow}
          >
            Follow
          </button>
          <button
            type="button"
            className="px-camera-btn"
            aria-label="Fit village"
            title="Zoom out to show the whole village"
            onClick={fitCamera}
          >
            Fit
          </button>
        </div>
      ) : null}

      {showCaption ? (
        <div
          className={
            variant === VillageCanvasVariant.Fullscreen
              ? "px-village-caption px-village-caption-pill"
              : "px-village-caption"
          }
          data-testid="seraph-village-caption"
        >
          {caption}
        </div>
      ) : null}
    </div>
  );
}
