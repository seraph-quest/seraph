import { useEffect, useState } from "react";
import { CompanionState } from "../../types";
import {
  AnimatedPixelSeraph,
  useReducedMotion,
  type CompanionActivity,
  type SeraphEmblemSize,
} from "./AnimatedPixelSeraph";

export interface CompanionPortraitProps {
  state: CompanionState;
  rms?: number;
  size?: SeraphEmblemSize;
  walkRangePx?: number;
  showGroundShadow?: boolean;
  showHalo?: boolean;
  className?: string;
  paused?: boolean;
}

const STATE_LABEL: Record<CompanionState, string> = {
  [CompanionState.Idle]: "Ready",
  [CompanionState.Listening]: "Listening",
  [CompanionState.Thinking]: "Thinking",
  [CompanionState.Speaking]: "Speaking",
  [CompanionState.Alert]: "Needs You",
};

const PATROL_STEP_MS = 180;
const PATROL_CYCLE_STEPS = 92;

function patrolAtStep(step: number, rangePx: number): { offsetX: number; activity: CompanionActivity } {
  const s = ((step % PATROL_CYCLE_STEPS) + PATROL_CYCLE_STEPS) % PATROL_CYCLE_STEPS;
  if (s < 12) {
    return { offsetX: 0, activity: "stand" };
  }
  if (s < 26) {
    const t = (s - 11) / 14;
    return { offsetX: Math.round(t * rangePx), activity: "walk_right" };
  }
  if (s < 38) {
    return { offsetX: rangePx, activity: "stand" };
  }
  if (s < 66) {
    const t = (s - 37) / 28;
    return { offsetX: Math.round((1 - t * 2) * rangePx), activity: "walk_left" };
  }
  if (s < 78) {
    return { offsetX: -rangePx, activity: "stand" };
  }
  const t = (s - 77) / 14;
  return { offsetX: Math.round((-1 + t) * rangePx), activity: "walk_right" };
}

export function CompanionPortrait({
  state,
  rms = 0,
  size = 128,
  walkRangePx = 0,
  showGroundShadow = false,
  showHalo = false,
  className = "",
  paused = false,
}: CompanionPortraitProps) {
  const [patrolStep, setPatrolStep] = useState(0);
  const [documentVisible, setDocumentVisible] = useState(
    () => (typeof document === "undefined" ? true : document.visibilityState !== "hidden"),
  );

  useEffect(() => {
    if (typeof document === "undefined") {
      return;
    }
    const onVisibilityChange = () => {
      setDocumentVisible(document.visibilityState !== "hidden");
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, []);

  const reducedMotion = useReducedMotion();
  const effectivePaused = paused || !documentVisible;
  const shouldPatrol = state === CompanionState.Idle && walkRangePx > 0 && !reducedMotion && !effectivePaused;

  useEffect(() => {
    if (!shouldPatrol || typeof window === "undefined") {
      setPatrolStep(0);
      return;
    }
    const timer = window.setInterval(() => {
      setPatrolStep((prev) => (prev + 1) % PATROL_CYCLE_STEPS);
    }, PATROL_STEP_MS);
    return () => window.clearInterval(timer);
  }, [shouldPatrol]);

  const { offsetX, activity } = shouldPatrol
    ? patrolAtStep(patrolStep, walkRangePx)
    : { offsetX: 0, activity: "stand" as CompanionActivity };

  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  // Quantize RMS lift to 2px pixel steps so the portrait never blurs off-grid.
  const rmsLiftPx =
    state === CompanionState.Listening || state === CompanionState.Speaking
      ? Math.round(clampedRms * 3) * 2
      : 0;

  let transform: string | undefined;
  if (offsetX !== 0 && rmsLiftPx > 0) {
    transform = `translate3d(${offsetX}px, -${rmsLiftPx}px, 0)`;
  } else if (offsetX !== 0) {
    transform = `translateX(${offsetX}px)`;
  } else if (rmsLiftPx > 0) {
    transform = `translateY(-${rmsLiftPx}px)`;
  }

  return (
    <div
      className={`px-portrait-motion--${state} ${className}`.trim()}
      data-companion-state={state}
      data-companion-activity={activity}
      data-paused={effectivePaused ? "true" : "false"}
      data-reduced-motion={reducedMotion ? "true" : "false"}
      style={{
        position: "relative",
        width: `${size}px`,
        height: `${size}px`,
        transform,
        transition:
          walkRangePx > 0
            ? activity === "stand"
              ? "transform 280ms ease-out"
              : "transform 180ms linear"
            : undefined,
      }}
    >
      {showHalo ? <span className="px-hud-emblem-halo" aria-hidden="true" /> : null}
      {showGroundShadow ? <span className="px-ground-shadow" aria-hidden="true" /> : null}
      <AnimatedPixelSeraph
        state={state}
        activity={activity}
        rms={clampedRms}
        size={size}
        paused={effectivePaused}
        label={`Seraph companion (${STATE_LABEL[state]})`}
      />
    </div>
  );
}

export { STATE_LABEL as COMPANION_STATE_LABELS };
