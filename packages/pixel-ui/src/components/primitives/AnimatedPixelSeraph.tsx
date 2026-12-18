import { useEffect, useState } from "react";
import { PIXEL_SPRITES } from "../../assets";
import { CompanionState } from "../../types";

export interface AnimatedPixelSeraphProps {
  state: CompanionState;
  rms?: number;
  size?: number;
  label?: string;
  className?: string;
}

const STATE_FRAME_INTERVAL_MS: Record<CompanionState, number> = {
  [CompanionState.Idle]: 340,
  [CompanionState.Listening]: 130,
  [CompanionState.Thinking]: 175,
  [CompanionState.Speaking]: 120,
  [CompanionState.Alert]: 200,
};

const STATE_SPRITE_HREF: Record<CompanionState, string> = {
  [CompanionState.Idle]: PIXEL_SPRITES.idle,
  [CompanionState.Listening]: PIXEL_SPRITES.listening,
  [CompanionState.Thinking]: PIXEL_SPRITES.thinking,
  [CompanionState.Speaking]: PIXEL_SPRITES.speaking,
  [CompanionState.Alert]: PIXEL_SPRITES.alert,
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

  useEffect(() => {
    setFrame(0);
    if (reducedMotion || typeof window === "undefined") {
      return;
    }
    const timer = window.setInterval(() => {
      setFrame((prev) => (prev + 1) % 8);
    }, STATE_FRAME_INTERVAL_MS[state]);
    return () => window.clearInterval(timer);
  }, [reducedMotion, state]);

  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const bodyBobY =
    !reducedMotion && (frame % 2 === 1 || clampedRms > 0.42)
      ? -1.5
      : 0;
  const [orbitX, orbitY] = ORBIT_COORDS[frame % ORBIT_COORDS.length];
  const spriteHref = STATE_SPRITE_HREF[state];

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 64 64"
      shapeRendering="crispEdges"
      role="img"
      aria-label={label}
      data-pixel-frame={frame}
      data-pixel-state={state}
      className={`px-sprite px-pixel-seraph px-pixel-seraph--${state} ${className}`.trim()}
      style={{ width: `${size}px`, height: `${size}px` }}
    >
      {/* Master 16-bit/32-bit Painterly Pixel-Art Seraph Guardian Sprite */}
      <g transform={`translate(0 ${bodyBobY})`}>
        <image
          href={spriteHref}
          x="4"
          y="4"
          width="56"
          height="56"
          preserveAspectRatio="xMidYMid meet"
          style={{ imageRendering: "pixelated" }}
        />
      </g>

      {/* Stepped 16-bit particle & aura overlays layered crisp on top */}
      {state === CompanionState.Idle && (
        <g>
          <PixelStar
            x={frame % 4 < 2 ? 9 : 11}
            y={frame % 2 === 0 ? 14 : 12}
            fill="#fde047"
          />
          <PixelStar
            x={frame % 4 < 2 ? 54 : 52}
            y={frame % 2 === 0 ? 11 : 13}
            fill="#7dd3fc"
          />
        </g>
      )}

      {state === CompanionState.Listening && (
        <g>
          <rect x="4" y={24 - (frame % 2) * 2} width="2" height="10" fill="#5eead4" />
          <rect x="58" y={24 - (frame % 2) * 2} width="2" height="10" fill="#5eead4" />
          {clampedRms > 0.2 && (
            <>
              <rect x="1" y="21" width="2" height="16" fill="#7dd3fc" />
              <rect x="61" y="21" width="2" height="16" fill="#7dd3fc" />
            </>
          )}
          <PixelStar x={frame % 2 === 0 ? 10 : 12} y={10} fill="#5eead4" />
          <PixelStar x={frame % 2 === 0 ? 54 : 52} y={10} fill="#fde047" />
        </g>
      )}

      {state === CompanionState.Thinking && (
        <g>
          <PixelStar x={orbitX} y={orbitY} fill="#fde047" />
          <rect
            x={Math.max(2, orbitX - 3)}
            y={Math.min(60, orbitY + 2)}
            width="2"
            height="2"
            fill="#7dd3fc"
          />
        </g>
      )}

      {state === CompanionState.Speaking && (
        <g>
          <PixelStar
            x={frame % 2 === 0 ? 7 : 9}
            y={18 - Math.round(clampedRms * 4)}
            fill="#fde047"
          />
          <PixelStar
            x={frame % 2 === 0 ? 57 : 55}
            y={18 - Math.round(clampedRms * 4)}
            fill="#fde047"
          />
          <PixelStar x={32} y={frame % 2 === 0 ? 4 : 3} fill="#7dd3fc" />
        </g>
      )}

      {state === CompanionState.Alert && (
        <g>
          <PixelStar x={12} y={frame % 2 === 0 ? 38 : 36} fill="#fde047" />
          <PixelStar x={52} y={frame % 2 === 0 ? 16 : 14} fill="#fbbf24" />
        </g>
      )}
    </svg>
  );
}
