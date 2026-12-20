import { useEffect, useState } from "react";
import { PIXEL_SPRITE_FRAMES, PIXEL_WALK_FRAMES } from "../../assets";
import { CompanionState } from "../../types";

export type CompanionActivity = "stand" | "walk_left" | "walk_right";

export interface AnimatedPixelSeraphProps {
  state: CompanionState;
  activity?: CompanionActivity;
  rms?: number;
  size?: 48 | 56 | 64 | 96 | 128;
  label?: string;
  className?: string;
  paused?: boolean;
}

const STATE_FRAME_INTERVAL_MS: Record<CompanionState, number> = {
  [CompanionState.Idle]: 520,
  [CompanionState.Listening]: 180,
  [CompanionState.Thinking]: 220,
  [CompanionState.Speaking]: 170,
  [CompanionState.Alert]: 260,
};

const WALK_FRAME_INTERVAL_MS = 170;

const ORBIT_COORDS: ReadonlyArray<readonly [number, number]> = [
  [32, 2],
  [44, 5],
  [49, 12],
  [43, 18],
  [32, 20],
  [20, 18],
  [15, 12],
  [21, 5],
];

function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(false);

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

function PixelStar({ x, y, fill }: { x: number; y: number; fill: string }) {
  return (
    <g fill={fill}>
      <rect x={x} y={y - 1} width="1" height="3" />
      <rect x={x - 1} y={y} width="3" height="1" />
    </g>
  );
}

export function AnimatedPixelSeraph({
  state,
  activity = "stand",
  rms = 0,
  size = 64,
  label = "Seraph companion",
  className = "",
  paused = false,
}: AnimatedPixelSeraphProps) {
  const reducedMotion = useReducedMotion();
  const documentVisible = useDocumentVisible();
  const animationPaused = reducedMotion || paused || !documentVisible;
  const [frame, setFrame] = useState(0);
  const isWalking =
    !animationPaused
    && state === CompanionState.Idle
    && (activity === "walk_left" || activity === "walk_right");
  const frames: ReadonlyArray<string> = isWalking
    ? activity === "walk_right"
      ? PIXEL_WALK_FRAMES.right
      : PIXEL_WALK_FRAMES.left
    : PIXEL_SPRITE_FRAMES[state];

  useEffect(() => {
    setFrame(0);
    if (animationPaused || typeof window === "undefined") {
      return;
    }
    const frameCount = frames.length;
    const intervalMs = isWalking ? WALK_FRAME_INTERVAL_MS : STATE_FRAME_INTERVAL_MS[state];
    const timer = window.setInterval(() => {
      setFrame((prev) => (prev + 1) % frameCount);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [animationPaused, frames.length, isWalking, state]);

  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const activeFrameIndex = reducedMotion ? 0 : frame % frames.length;
  const spriteHref = frames[activeFrameIndex];
  const [orbitX, orbitY] = ORBIT_COORDS[frame % ORBIT_COORDS.length];

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 64 64"
      shapeRendering="geometricPrecision"
      role="img"
      aria-label={label}
      data-pixel-frame={activeFrameIndex}
      data-frame-count={frames.length}
      data-pixel-state={state}
      data-pixel-activity={isWalking ? activity : "stand"}
      className={`px-pixel-seraph px-pixel-seraph--${state} ${className}`.trim()}
      style={{ position: "relative", zIndex: 1, width: `${size}px`, height: `${size}px` }}
    >
      {/* Multi-frame 2x Retina RGBA Seraph Guardian animation (128x128 -> 64x64 logical) */}
      <image
        href={spriteHref}
        x="0"
        y="0"
        width="64"
        height="64"
        preserveAspectRatio="xMidYMid meet"
        style={{ imageRendering: "auto" }}
      />

      {/* Trailing pixel stardust motes while walking left or right */}
      {isWalking && (
        <g>
          <rect
            x={activity === "walk_right" ? 7 - (frame % 2) * 2 : 55 + (frame % 2) * 2}
            y={50 - (frame % 2) * 2}
            width="2"
            height="2"
            fill="#fde047"
          />
          <rect
            x={activity === "walk_right" ? 11 - (frame % 2) : 51 + (frame % 2)}
            y={46 + (frame % 2)}
            width="1"
            height="1"
            fill="#7dd3fc"
          />
        </g>
      )}

      {/* Crisp pixel ambient sparks anchored in outer halo (zero whole-body shaking/bobbing) */}
      {state === CompanionState.Listening && (
        <g>
          <rect x="3" y={24 - (frame % 2) * 2} width="2" height="10" fill="#5eead4" />
          <rect x="59" y={24 - (frame % 2) * 2} width="2" height="10" fill="#5eead4" />
          {clampedRms > 0.2 ? (
            <>
              <rect x="1" y="21" width="2" height="16" fill="#7dd3fc" />
              <rect x="61" y="21" width="2" height="16" fill="#7dd3fc" />
            </>
          ) : null}
        </g>
      )}

      {state === CompanionState.Thinking && !reducedMotion && (
        <g>
          <PixelStar x={orbitX} y={orbitY} fill="#fde047" />
        </g>
      )}

      {state === CompanionState.Speaking && clampedRms > 0.25 && !reducedMotion && (
        <g>
          <PixelStar x={32} y={frame % 2 === 0 ? 4 : 3} fill="#7dd3fc" />
        </g>
      )}
    </svg>
  );
}
