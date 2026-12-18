import { useEffect, useMemo, useRef, useState } from "react";
import { CompanionState, ThemeMode } from "../types";
import { VILLAGE_LANDMARKS } from "./map";
import { resolveVillageTimeOfDay, VILLAGE_PALETTES } from "./palettes";
import { createInitialAgentState, stepVillageAgent } from "./pathfinding";
import { getVillageCaption, renderVillageFrame } from "./renderer";
import {
  VILLAGE_COLS,
  VILLAGE_HEIGHT,
  VILLAGE_ROWS,
  VILLAGE_WIDTH,
  type PixelRenderSurface,
  type VillageAgentState,
  type VillageLandmark,
  type VillageLandmarkId,
  type VillageTimeOfDay,
} from "./types";

export interface SeraphVillageCanvasProps {
  state: CompanionState;
  theme: ThemeMode;
  rms?: number;
  paused?: boolean;
  pendingApprovals?: number;
  timeOfDayOverride?: VillageTimeOfDay;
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

export function SeraphVillageCanvas({
  state,
  theme,
  rms = 0,
  paused = false,
  pendingApprovals = 0,
  timeOfDayOverride,
  onSelectLandmark,
  className = "",
}: SeraphVillageCanvasProps) {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const agentRef = useRef<VillageAgentState>(createInitialAgentState());
  const tickRef = useRef<number>(0);

  const [hoveredLandmark, setHoveredLandmark] = useState<VillageLandmarkId | null>(null);
  const [scale, setScale] = useState<number>(1);
  const [containerWidth, setContainerWidth] = useState<number>(VILLAGE_WIDTH);
  const [caption, setCaption] = useState<string>(() =>
    getVillageCaption(agentRef.current, null, state, pendingApprovals),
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

  const latestRef = useRef({
    hoveredLandmark,
    palette,
    pendingApprovals,
    rms,
    state,
    timeOfDay,
  });
  latestRef.current = {
    hoveredLandmark,
    palette,
    pendingApprovals,
    rms,
    state,
    timeOfDay,
  };

  // Integer-scale the 256×160 canvas cleanly to fit its container's content box.
  useEffect(() => {
    const el = wrapRef.current;
    if (!el) {
      return;
    }
    const measureContentWidth = () => {
      const rectWidth = el.getBoundingClientRect().width;
      if (typeof window === "undefined" || typeof window.getComputedStyle !== "function") {
        return rectWidth;
      }
      const style = window.getComputedStyle(el);
      const padBorder =
        parseFloat(style.borderLeftWidth || "0")
        + parseFloat(style.borderRightWidth || "0")
        + parseFloat(style.paddingLeft || "0")
        + parseFloat(style.paddingRight || "0");
      return Math.max(0, rectWidth - (Number.isFinite(padBorder) ? padBorder : 0));
    };
    const updateScale = (width: number) => {
      if (!Number.isFinite(width) || width <= 0) return;
      setContainerWidth(width);
      const next = Math.max(1, Math.floor(width / VILLAGE_WIDTH));
      setScale(next);
    };
    updateScale(measureContentWidth());
    if (typeof ResizeObserver === "undefined") {
      return;
    }
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      updateScale(entry.contentRect?.width ?? measureContentWidth());
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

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
      tick: tickRef.current,
      hoveredLandmark: overrideHover !== undefined ? overrideHover : latest.hoveredLandmark,
      pendingApprovals: latest.pendingApprovals,
      rms: clampedRms,
    });
  };

  // Render immediately on any visual prop change (even when paused / reduced-motion).
  useEffect(() => {
    drawCurrentFrame();
    setCaption(getVillageCaption(agentRef.current, hoveredLandmark, state, pendingApprovals));
  }, [hoveredLandmark, palette, pendingApprovals, rms, state, timeOfDay]);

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
      const next = stepVillageAgent(prev, latest.state, latest.pendingApprovals);
      agentRef.current = next;
      drawCurrentFrame();
      if (
        next.targetLandmark !== prev.targetLandmark ||
        next.moving !== prev.moving
      ) {
        setCaption(
          getVillageCaption(next, latest.hoveredLandmark, latest.state, latest.pendingApprovals),
        );
      }
    }, VILLAGE_TICK_MS);
    return () => window.clearInterval(timer);
  }, [effectivelyPaused]);

  return (
    <div
      className={`px-village-stage ${className}`.trim()}
      data-testid="seraph-village-world"
      data-time-of-day={timeOfDay}
    >
      <div
        ref={wrapRef}
        className="px-village-canvas-wrap"
        style={{ backgroundColor: palette.leafDark }}
      >
        <div
          className="px-village-canvas-inner"
          style={
            containerWidth >= VILLAGE_WIDTH
              ? { width: `${VILLAGE_WIDTH * scale}px`, height: `${VILLAGE_HEIGHT * scale}px` }
              : { width: "100%", aspectRatio: `${VILLAGE_WIDTH} / ${VILLAGE_HEIGHT}` }
          }
        >
          <canvas
            ref={canvasRef}
            width={VILLAGE_WIDTH}
            height={VILLAGE_HEIGHT}
            className="px-village-canvas"
            aria-hidden="true"
          />
          <div className="px-village-hotspots">
            {VILLAGE_LANDMARKS.map((lm) => (
              <button
                key={lm.id}
                type="button"
                className="px-village-hotspot"
                aria-label={`${lm.label} — ${lm.hint}`}
                title={`${lm.label} — ${lm.hint}`}
                data-landmark={lm.id}
                style={{
                  left: `${(lm.bounds.col / VILLAGE_COLS) * 100}%`,
                  top: `${(lm.bounds.row / VILLAGE_ROWS) * 100}%`,
                  width: `${(lm.bounds.w / VILLAGE_COLS) * 100}%`,
                  height: `${(lm.bounds.h / VILLAGE_ROWS) * 100}%`,
                }}
                onMouseEnter={() => setHoveredLandmark(lm.id)}
                onMouseLeave={() => setHoveredLandmark((prev) => (prev === lm.id ? null : prev))}
                onFocus={() => setHoveredLandmark(lm.id)}
                onBlur={() => setHoveredLandmark((prev) => (prev === lm.id ? null : prev))}
                onClick={() => onSelectLandmark(lm)}
              />
            ))}
          </div>
        </div>
      </div>
      <div className="px-village-caption" data-testid="seraph-village-caption">
        {caption}
      </div>
    </div>
  );
}
