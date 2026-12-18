import { useEffect, useState } from "react";
import { CompanionState } from "../../types";

export interface AnimatedPixelSeraphProps {
  state: CompanionState;
  rms?: number;
  size?: number;
  label?: string;
  className?: string;
}

const STATE_FRAME_INTERVAL_MS: Record<CompanionState, number> = {
  [CompanionState.Idle]: 380,
  [CompanionState.Listening]: 130,
  [CompanionState.Thinking]: 190,
  [CompanionState.Speaking]: 125,
  [CompanionState.Alert]: 210,
};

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
  const phase = frame % 4;
  const isHappyBlink = state === CompanionState.Idle && frame === 7;
  const bodyBobY =
    !reducedMotion && (frame % 2 === 1 || clampedRms > 0.4)
      ? -1
      : 0;
  const wingsRaised =
    state === CompanionState.Listening
    || (state === CompanionState.Speaking && frame % 2 === 0)
    || state === CompanionState.Alert;
  const mouthOpen =
    state === CompanionState.Speaking && (frame % 2 === 0 || clampedRms > 0.2);

  const eyeColor =
    state === CompanionState.Listening
      ? "#059669"
      : state === CompanionState.Alert
        ? "#e11d48"
        : state === CompanionState.Speaking
          ? "#d97706"
          : "#0284c7";

  const auraColor =
    state === CompanionState.Listening
      ? "#34d399"
      : state === CompanionState.Thinking
        ? "#38bdf8"
        : state === CompanionState.Speaking
          ? "#facc15"
          : state === CompanionState.Alert
            ? "#fb7185"
            : "#7dd3fc";

  const orbitCoords: ReadonlyArray<readonly [number, number]> = [
    [11, 1],
    [16, 2],
    [12, 3],
    [7, 2],
  ];
  const [orbitX, orbitY] = orbitCoords[phase];

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      shapeRendering="crispEdges"
      role="img"
      aria-label={label}
      data-pixel-frame={frame}
      data-pixel-state={state}
      className={`px-sprite px-pixel-seraph px-pixel-seraph--${state} ${className}`.trim()}
      style={{ width: `${size}px`, height: `${size}px` }}
    >
      {/* Floating Fantasy RPG pixel sparkles & runes */}
      {state === CompanionState.Idle && (
        <g fill={frame % 2 === 0 ? "#facc15" : "#38bdf8"}>
          <rect x={frame % 4 < 2 ? 3 : 2} y="5" width="1" height="1" />
          <rect x={frame % 4 < 2 ? 20 : 21} y="4" width="1" height="1" />
          <rect x="12" y={frame % 2 === 0 ? 1 : 2} width="1" height="1" fill="#fef08a" />
        </g>
      )}
      {state === CompanionState.Listening && (
        <g fill={auraColor}>
          <rect x="2" y={frame % 2 === 0 ? 7 : 6} width="1" height="3" />
          <rect x="21" y={frame % 2 === 0 ? 7 : 6} width="1" height="3" />
          {clampedRms > 0.2 && <rect x="1" y="9" width="1" height="4" fill="#38bdf8" />}
          {clampedRms > 0.2 && <rect x="22" y="9" width="1" height="4" fill="#38bdf8" />}
          <rect x={frame % 2 === 0 ? 11 : 12} y="1" width="2" height="1" fill="#fef08a" />
        </g>
      )}
      {state === CompanionState.Thinking && (
        <g fill="#facc15">
          <rect x={orbitX} y={orbitY} width="2" height="1" />
          <rect x={orbitX + 1} y={orbitY > 0 ? orbitY - 1 : 0} width="1" height="1" fill="#7dd3fc" />
        </g>
      )}
      {state === CompanionState.Speaking && (
        <g fill="#facc15">
          <rect x="1" y={frame % 2 === 0 ? 9 : 7} width="1" height="3" />
          <rect x="22" y={frame % 2 === 0 ? 9 : 7} width="1" height="3" />
          <rect x={frame % 2 === 0 ? 10 : 12} y="1" width="2" height="1" fill="#38bdf8" />
        </g>
      )}
      {state === CompanionState.Alert && (frame % 2 === 0) && (
        <g fill="#fb7185">
          <rect x="11" y="0" width="2" height="3" />
          <rect x="11" y="4" width="2" height="1" fill="#facc15" />
        </g>
      )}

      {/* Bright 16-bit Fantasy RPG Seraph Guardian Spirit */}
      <g transform={`translate(0 ${bodyBobY})`}>
        {/* Golden sun-crest feather tufts */}
        <rect x="6" y="4" width="2" height="2" fill="#f59e0b" />
        <rect x="16" y="4" width="2" height="2" fill="#f59e0b" />
        <rect x="7" y="3" width="1" height="1" fill="#fef08a" />
        <rect x="16" y="3" width="1" height="1" fill="#fef08a" />

        {/* Warm oak-chestnut outline (storybook RPG outline, never dull black) */}
        <rect x="8" y="5" width="8" height="1" fill="#3b2514" />
        <rect x="6" y="6" width="12" height="1" fill="#3b2514" />
        <rect x="5" y="7" width="14" height="8" fill="#3b2514" />
        <rect x="6" y="15" width="12" height="4" fill="#3b2514" />
        <rect x="8" y="19" width="8" height="2" fill="#3b2514" />

        {/* Sky-azure crown & golden brow gem */}
        <rect x="8" y="6" width="8" height="1" fill="#7dd3fc" />
        <rect x="7" y="7" width="10" height="2" fill="#38bdf8" />
        <rect x="11" y="6" width="2" height="2" fill="#facc15" />

        {/* Luminous sunlit-cream facial disc with rosy cheeks */}
        <rect x="6" y="9" width="12" height="5" fill="#fffbeb" />
        <rect x="7" y="8" width="4" height="1" fill="#bae6fd" />
        <rect x="13" y="8" width="4" height="1" fill="#bae6fd" />
        <rect x="6" y="12" width="2" height="1" fill="#fda4af" />
        <rect x="16" y="12" width="2" height="1" fill="#fda4af" />

        {/* Cheerful Expressive Eyes */}
        {isHappyBlink ? (
          <>
            <rect x="8" y="10" width="1" height="1" fill="#6b4b2a" />
            <rect x="9" y="9" width="1" height="1" fill="#6b4b2a" />
            <rect x="10" y="10" width="1" height="1" fill="#6b4b2a" />
            <rect x="13" y="10" width="1" height="1" fill="#6b4b2a" />
            <rect x="14" y="9" width="1" height="1" fill="#6b4b2a" />
            <rect x="15" y="10" width="1" height="1" fill="#6b4b2a" />
          </>
        ) : (
          <>
            <rect x="8" y="10" width="3" height="2" fill={eyeColor} />
            <rect x="13" y="10" width="3" height="2" fill={eyeColor} />
            <rect x="9" y="10" width="1" height="1" fill="#ffffff" />
            <rect x="14" y="10" width="1" height="1" fill="#ffffff" />
          </>
        )}

        {/* Golden Beak (animated when Speaking) */}
        <rect x="11" y="11" width="2" height="2" fill="#f59e0b" />
        {mouthOpen ? (
          <rect x="11" y="13" width="2" height="1" fill="#fb7185" />
        ) : (
          <rect x="11" y="13" width="2" height="1" fill="#fef08a" />
        )}

        {/* Sunlit ivory belly + glowing sky-crystal medallion */}
        <rect x="8" y="14" width="8" height="4" fill="#fef3c7" />
        <rect x="9" y="15" width="6" height="3" fill="#fffaf0" />
        <rect x="11" y="15" width="2" height="2" fill="#38bdf8" />
        <rect x="11" y="15" width="1" height="1" fill="#e0f2fe" />

        {/* Celestial Azure & Gold Wings */}
        {wingsRaised ? (
          <>
            <rect x="3" y="9" width="2" height="5" fill="#3b2514" />
            <rect x="4" y="10" width="2" height="4" fill="#38bdf8" />
            <rect x="4" y="11" width="1" height="2" fill="#facc15" />
            <rect x="19" y="9" width="2" height="5" fill="#3b2514" />
            <rect x="18" y="10" width="2" height="4" fill="#38bdf8" />
            <rect x="19" y="11" width="1" height="2" fill="#facc15" />
          </>
        ) : (
          <>
            <rect x="5" y="11" width="2" height="6" fill="#0ea5e9" />
            <rect x="6" y="12" width="1" height="4" fill="#7dd3fc" />
            <rect x="17" y="11" width="2" height="6" fill="#0ea5e9" />
            <rect x="17" y="12" width="1" height="4" fill="#7dd3fc" />
          </>
        )}

        {/* Azure tail feather & sunlit gold talons */}
        <rect x="9" y="19" width="6" height="1" fill="#0284c7" />
        <rect x="8" y="20" width="2" height="1" fill="#facc15" />
        <rect x="14" y="20" width="2" height="1" fill="#facc15" />
      </g>
    </svg>
  );
}
