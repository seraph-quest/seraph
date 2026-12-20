import { useEffect, useId, useState, type CSSProperties } from "react";
import { SERAPH_ANGEL_DARK, SERAPH_ANGEL_LIGHT } from "../../assets";
import { CompanionState } from "../../types";
import { SeraphMark } from "./PixelIcon";

export type CompanionActivity = "stand" | "walk_left" | "walk_right";
export type SeraphEmblemSize = 28 | 48 | 56 | 64 | 72 | 96 | 128 | 140 | 160;

export interface AnimatedPixelSeraphProps {
  state: CompanionState;
  activity?: CompanionActivity;
  rms?: number;
  size?: SeraphEmblemSize;
  label?: string;
  className?: string;
  paused?: boolean;
}

export function useReducedMotion(): boolean {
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

const VERNIER_ANGLES = Array.from({ length: 24 }, (_, idx) => idx * 15);

/**
 * Kinetic Male 6-Winged Marble Angel Emblem.
 * Zero setInterval sprite swapping — pairs transparent @2x Light/Dark sculpted marble assets
 * with GPU-only CSS/SVG orbital, Platonic icosahedron, harmonic wave, and solar-ember layers.
 * At compact sizes (<= 32px), automatically switches to the crisp monochrome-friendly SeraphMark.
 */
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
  const emberGradId = `seraph-ember-${useId().replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const animationPaused = reducedMotion || paused || !documentVisible;
  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;

  if (size <= 32) {
    return (
      <span
        className={`px-pixel-seraph px-pixel-seraph--compact px-pixel-seraph--${state} ${className}`.trim()}
        data-pixel-state={state}
        data-pixel-activity={activity}
        data-reduced-motion={reducedMotion ? "true" : "false"}
        data-paused={animationPaused ? "true" : "false"}
        style={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          width: `${size}px`,
          height: `${size}px`,
          color: state === CompanionState.Alert ? "var(--px-warn)" : "var(--px-gold-stroke)",
        }}
      >
        <SeraphMark size={size} label={label} />
      </span>
    );
  }

  const rootStyle: CSSProperties & Record<string, string | number> = {
    position: "relative",
    zIndex: 1,
    width: `${size}px`,
    height: `${size}px`,
    "--seraph-rms": clampedRms.toFixed(3),
  };

  const haloStroke =
    state === CompanionState.Alert
      ? "var(--px-warn)"
      : state === CompanionState.Listening
        ? "var(--px-good)"
        : state === CompanionState.Thinking
          ? "var(--px-accent)"
          : "var(--px-gold-stroke)";

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 100 100"
      shapeRendering="geometricPrecision"
      role="img"
      aria-label={label}
      data-pixel-state={state}
      data-pixel-activity={activity}
      data-reduced-motion={reducedMotion ? "true" : "false"}
      data-paused={animationPaused ? "true" : "false"}
      className={`px-pixel-seraph px-pixel-seraph--${state} ${className}`.trim()}
      style={rootStyle}
    >
      <defs>
        <radialGradient id={emberGradId} cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="var(--px-gold-fill)" stopOpacity="0.9" />
          <stop offset="48%" stopColor="var(--px-accent)" stopOpacity="0.22" />
          <stop offset="100%" stopColor="var(--px-gold-fill)" stopOpacity="0" />
        </radialGradient>
      </defs>

      {/* Outer rotating Euclidean vernier ring + symmetric orbital telemetry nodes */}
      <g className="px-angel-vernier" data-layer="vernier-ring" aria-hidden="true">
        <circle
          cx="50"
          cy="50"
          r="46"
          fill="none"
          stroke={haloStroke}
          strokeWidth="1.35"
          strokeDasharray="6 4"
          opacity="0.88"
        />
        {VERNIER_ANGLES.map((deg) => {
          const rad = (deg * Math.PI) / 180;
          const isMajor = deg % 45 === 0;
          const r1 = isMajor ? 42.2 : 44;
          const r2 = 46;
          return (
            <line
              key={deg}
              x1={50 + Math.cos(rad) * r1}
              y1={50 + Math.sin(rad) * r1}
              x2={50 + Math.cos(rad) * r2}
              y2={50 + Math.sin(rad) * r2}
              stroke={isMajor ? haloStroke : "var(--px-line-strong)"}
              strokeWidth={isMajor ? "1.35" : "0.75"}
              opacity={isMajor ? "0.9" : "0.52"}
            />
          );
        })}
        <circle cx="50" cy="4" r="2.2" fill={haloStroke} />
        <circle cx="50" cy="96" r="2.2" fill={haloStroke} />
      </g>

      {/* Counter-rotating Platonic wireframe hexagram behind the angel */}
      <g className="px-angel-platonic" data-layer="platonic-wireframe" aria-hidden="true">
        <polygon
          points="50,11 83.8,69.5 16.2,69.5"
          fill="none"
          stroke="var(--px-pcb-cobalt)"
          strokeWidth="1.3"
          opacity={state === CompanionState.Thinking ? "0.95" : "0.62"}
        />
        <polygon
          points="50,89 16.2,30.5 83.8,30.5"
          fill="none"
          stroke="var(--px-pcb-gold)"
          strokeWidth="1.3"
          opacity={state === CompanionState.Thinking ? "0.9" : "0.56"}
        />
        <circle cx="50" cy="11" r="1.9" fill="var(--px-accent)" />
        <circle cx="50" cy="89" r="1.9" fill="var(--px-accent)" />
      </g>

      {/* Harmonic listening / speaking wave ring */}
      {(state === CompanionState.Listening || state === CompanionState.Speaking || state === CompanionState.Thinking) ? (
        <circle
          className="px-angel-harmonic"
          data-layer="harmonic-ring"
          cx="50"
          cy="50"
          r={40 + clampedRms * 3.5}
          fill="none"
          stroke={haloStroke}
          strokeWidth={1.5 + clampedRms * 1.2}
          strokeDasharray={state === CompanionState.Thinking ? "4 4" : undefined}
          aria-hidden="true"
        />
      ) : null}

      {/* Dual theme-matched @2x transparent Male 6-Winged Marble Angel + coupled wing rays + aligned solar core */}
      <g className="px-angel-body" data-layer="angel-body">
        <g data-layer="wing-rays" aria-hidden="true">
          <g className="px-angel-wings-left">
            <path d="M 38 42 Q 20 26 14 14" fill="none" stroke={haloStroke} strokeWidth="1.25" strokeLinecap="round" opacity="0.62" />
            <path d="M 36 48 Q 16 46 6 42" fill="none" stroke="var(--px-accent)" strokeWidth="1.2" strokeLinecap="round" opacity="0.58" />
            <path d="M 38 56 Q 22 68 15 80" fill="none" stroke={haloStroke} strokeWidth="1.15" strokeLinecap="round" opacity="0.54" />
          </g>
          <g className="px-angel-wings-right">
            <path d="M 62 42 Q 80 26 86 14" fill="none" stroke={haloStroke} strokeWidth="1.25" strokeLinecap="round" opacity="0.62" />
            <path d="M 64 48 Q 84 46 94 42" fill="none" stroke="var(--px-accent)" strokeWidth="1.2" strokeLinecap="round" opacity="0.58" />
            <path d="M 62 56 Q 78 68 85 80" fill="none" stroke={haloStroke} strokeWidth="1.15" strokeLinecap="round" opacity="0.54" />
          </g>
        </g>

        <image
          className="px-angel-img px-angel-img--light"
          href={SERAPH_ANGEL_LIGHT}
          x="4"
          y="4"
          width="92"
          height="92"
          preserveAspectRatio="xMidYMid meet"
        />
        <image
          className="px-angel-img px-angel-img--dark"
          href={SERAPH_ANGEL_DARK}
          x="4"
          y="4"
          width="92"
          height="92"
          preserveAspectRatio="xMidYMid meet"
        />

        {/* Warm incandescent solar ember + equilateral rotating Platonic core aligned to each asset's cupped hands */}
        <g data-layer="solar-core" aria-hidden="true">
          <g className="px-angel-core--light" transform="translate(53.1 48.5)">
            <circle className="px-angel-ember" cx="0" cy="0" r="14" fill={`url(#${emberGradId})`} />
            <g className="px-angel-core-spin">
              <polygon points="0,-7.5 7.5,0 0,7.5 -7.5,0" fill="none" stroke="var(--px-gold-stroke)" strokeWidth="1.0" opacity="0.86" />
              <polygon points="-5.3,-5.3 5.3,-5.3 5.3,5.3 -5.3,5.3" fill="none" stroke="var(--px-accent)" strokeWidth="0.75" opacity="0.66" />
            </g>
          </g>
          <g className="px-angel-core--dark" transform="translate(50.2 58.1)">
            <circle className="px-angel-ember" cx="0" cy="0" r="14" fill={`url(#${emberGradId})`} />
            <g className="px-angel-core-spin">
              <polygon points="0,-7.5 7.5,0 0,7.5 -7.5,0" fill="none" stroke="var(--px-gold-stroke)" strokeWidth="1.0" opacity="0.88" />
              <polygon points="-5.3,-5.3 5.3,-5.3 5.3,5.3 -5.3,5.3" fill="none" stroke="var(--px-accent)" strokeWidth="0.75" opacity="0.68" />
            </g>
          </g>
        </g>
      </g>

      {/* High-contrast geometric diamond lock on Alert / Needs You */}
      {state === CompanionState.Alert ? (
        <g className="px-angel-alert-lock" data-layer="alert-lock" aria-hidden="true">
          <polygon
            points="50,3 97,50 50,97 3,50"
            fill="none"
            stroke="var(--px-warn)"
            strokeWidth="1.6"
          />
          <circle cx="84" cy="16" r="5" fill="var(--px-warn)" stroke="var(--px-bg-1)" strokeWidth="1.5" />
        </g>
      ) : null}
    </svg>
  );
}
