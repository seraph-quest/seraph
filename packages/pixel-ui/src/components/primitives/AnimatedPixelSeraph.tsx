import { useEffect, useState } from "react";
import { PIXEL_SPRITE_FRAMES } from "../../assets";
import { CompanionState } from "../../types";

export interface AnimatedPixelSeraphProps {
  state: CompanionState;
  rms?: number;
  size?: 48 | 56 | 64 | 96 | 128;
  label?: string;
  className?: string;
}

const STATE_FRAME_INTERVAL_MS: Record<CompanionState, number> = {
  [CompanionState.Idle]: 420,
  [CompanionState.Listening]: 180,
  [CompanionState.Thinking]: 220,
  [CompanionState.Speaking]: 170,
  [CompanionState.Alert]: 260,
};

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
  rms = 0,
  size = 64,
  label = "Seraph companion",
  className = "",
}: AnimatedPixelSeraphProps) {
  const reducedMotion = useReducedMotion();
  const [frame, setFrame] = useState(0);
  const frames = PIXEL_SPRITE_FRAMES[state];

  useEffect(() => {
    setFrame(0);
    if (reducedMotion || typeof window === "undefined") {
      return;
    }
    const frameCount = PIXEL_SPRITE_FRAMES[state].length;
    const timer = window.setInterval(() => {
      setFrame((prev) => (prev + 1) % frameCount);
    }, STATE_FRAME_INTERVAL_MS[state]);
    return () => window.clearInterval(timer);
  }, [reducedMotion, state]);

  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const activeFrameIndex = reducedMotion ? 0 : frame % frames.length;
  const spriteHref = frames[activeFrameIndex];
  const [orbitX, orbitY] = ORBIT_COORDS[frame % ORBIT_COORDS.length];

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 64 64"
      shapeRendering="crispEdges"
      role="img"
      aria-label={label}
      data-pixel-frame={activeFrameIndex}
      data-frame-count={frames.length}
      data-pixel-state={state}
      className={`px-sprite px-pixel-seraph px-pixel-seraph--${state} ${className}`.trim()}
      style={{ width: `${size}px`, height: `${size}px` }}
    >
      {/* Multi-frame 16-bit SNES/GBA pixel-art living Seraph Guardian animation */}
      <image
        href={spriteHref}
        x="4"
        y="4"
        width="56"
        height="56"
        preserveAspectRatio="xMidYMid meet"
        style={{ imageRendering: "pixelated" }}
      />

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
