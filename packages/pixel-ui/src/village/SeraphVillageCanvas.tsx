import { useEffect, useMemo, useRef, useState, type CSSProperties, type MouseEvent } from "react";
import { PIXEL_VILLAGE_BACKDROPS } from "../assets";
import { CompanionState, ThemeMode } from "../types";
import { VILLAGE_LANDMARKS } from "./map";
import { resolveVillageTimeOfDay, VILLAGE_PALETTES } from "./palettes";
import {
  createInitialAgentState,
  findNearestWalkableTile,
  preferredLandmarkForState,
  stepVillageAgent,
} from "./pathfinding";
import { getVillageCaption, renderVillageFrame } from "./renderer";
import {
  VILLAGE_COLS,
  VILLAGE_HEIGHT,
  VILLAGE_ROWS,
  VILLAGE_WIDTH,
  VillageActivityKind,
  VillageCanvasVariant,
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
  onCaptionChange?: (caption: string) => void;
  interactive?: boolean;
  allowClickToStroll?: boolean;
  onSelectLandmark: (landmark: VillageLandmark) => void;
  className?: string;
}

const VILLAGE_TICK_MS = 125;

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

function computeCamNorm(agent: VillageAgentState): number {
  const raw = (agent.pxX + 8) / VILLAGE_WIDTH;
  if (!Number.isFinite(raw)) {
    return 0.5;
  }
  return Math.min(1, Math.max(0, raw));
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
  onCaptionChange,
  interactive = true,
  allowClickToStroll = false,
  onSelectLandmark,
  className = "",
}: SeraphVillageCanvasProps) {
  const stageBoxRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const agentRef = useRef<VillageAgentState>(createInitialAgentState());
  const strollGoalRef = useRef<VillagePoint | null>(null);
  const lastCamNormRef = useRef<number>(computeCamNorm(agentRef.current));
  const tickRef = useRef<number>(0);

  const [hoveredLandmark, setHoveredLandmark] = useState<VillageLandmarkId | null>(null);
  const [camNorm, setCamNorm] = useState<number>(lastCamNormRef.current);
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

  // Notify parent whenever caption changes (lets shell render caption pill above scrim/main).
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
  // Reads latest props via latestRef so rapid rms/hover updates never reset the timer.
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
      const nextCam = computeCamNorm(next);
      if (Math.abs(nextCam - lastCamNormRef.current) >= 0.01) {
        lastCamNormRef.current = nextCam;
        setCamNorm(nextCam);
      }
      drawCurrentFrame();
      if (
        next.targetLandmark !== prev.targetLandmark
        || next.moving !== prev.moving
      ) {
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

  const handleStageClick = (event: MouseEvent<HTMLDivElement>) => {
    if (!allowClickToStroll || !interactive || effectivelyPaused) {
      return;
    }
    if ((event.target as HTMLElement | null)?.closest(".px-village-hotspot")) {
      return;
    }
    const el = stageBoxRef.current;
    if (!el) {
      return;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) {
      return;
    }
    const col = ((event.clientX - rect.left) / rect.width) * VILLAGE_COLS;
    const row = ((event.clientY - rect.top) / rect.height) * VILLAGE_ROWS;
    const goal = findNearestWalkableTile(col, row);
    if (!goal) {
      return;
    }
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

  const stageStyle = {
    "--px-cam-norm": camNorm.toFixed(3),
  } as CSSProperties;

  return (
    <div
      className={`px-village-stage px-village-stage--${variant} ${className}`.trim()}
      data-testid="seraph-village-world"
      data-time-of-day={timeOfDay}
      data-variant={variant}
      data-zoom-mode={zoomMode}
      style={{ backgroundColor: palette.leafDark }}
    >
      <div className="px-world-backdrop">
        <div
          ref={stageBoxRef}
          className={`px-world-stage-box px-world-stage-box--${zoomMode}${allowClickToStroll && interactive ? " px-world-stage-box--strollable" : ""}`}
          style={stageStyle}
          onClick={handleStageClick}
        >
          <img
            src={backdropSrc}
            alt=""
            className="px-village-backdrop"
            data-testid="seraph-village-backdrop"
            draggable={false}
          />
          <canvas
            ref={canvasRef}
            width={VILLAGE_WIDTH}
            height={VILLAGE_HEIGHT}
            className="px-village-canvas"
            aria-hidden="true"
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
                    className={`px-village-hotspot-tip${lm.bounds.row < 2 ? " px-village-hotspot-tip--below" : ""}`}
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
