import { useEffect, useId, useState, type CSSProperties } from "react";
import { SERAPH_ANGEL_DARK, SERAPH_ANGEL_LIGHT } from "../../assets";
import { CompanionState } from "../../types";
import { SeraphMark } from "./PixelIcon";

export type CompanionActivity = "stand" | "walk_left" | "walk_right";
export type SeraphEmblemSize = 28 | 48 | 56 | 64 | 96 | 128 | 140 | 160;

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
        <radialGradient id={emberGradId} cx="50%" cy="56%" r="22%">
          <stop offset="0%" stopColor="var(--px-gold-fill)" stopOpacity="0.9" />
          <stop offset="48%" stopColor="var(--px-accent)" stopOpacity="0.22" />
          <stop offset="100%" stopColor="var(--px-gold-fill)" stopOpacity="0" />
        </radialGradient>
      </defs>

      {/* Outer rotating Euclidean vernier ring */}
      <g className="px-angel-vernier" data-layer="vernier-ring" aria-hidden="true">
        <circle
          cx="50"
          cy="50"
          r="46"
          fill="none"
          stroke={haloStroke}
          strokeWidth="0.9"
          strokeDasharray="6 4"
          opacity="0.72"
        />
        {VERNIER_ANGLES.map((deg) => {
          const rad = (deg * Math.PI) / 180;
          const isMajor = deg % 45 === 0;
          const r1 = isMajor ? 42.5 : 44;
          const r2 = 46;
          return (
            <line
              key={deg}
              x1={50 + Math.cos(rad) * r1}
              y1={50 + Math.sin(rad) * r1}
              x2={50 + Math.cos(rad) * r2}
              y2={50 + Math.sin(rad) * r2}
              stroke={isMajor ? haloStroke : "var(--px-line-strong)"}
              strokeWidth={isMajor ? "1.1" : "0.65"}
              opacity={isMajor ? "0.78" : "0.42"}
            />
          );
        })}
      </g>

      {/* Counter-rotating Platonic wireframe hexagram behind the angel */}
      <g className="px-angel-platonic" data-layer="platonic-wireframe" aria-hidden="true">
        <polygon
          points="50,11 83.8,69.5 16.2,69.5"
          fill="none"
          stroke="var(--px-pcb-cobalt)"
          strokeWidth="0.85"
          opacity={state === CompanionState.Thinking ? "0.9" : "0.48"}
        />
        <polygon
          points="50,89 16.2,30.5 83.8,30.5"
          fill="none"
          stroke="var(--px-pcb-gold)"
          strokeWidth="0.85"
          opacity={state === CompanionState.Thinking ? "0.85" : "0.44"}
        />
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
          strokeWidth={1 + clampedRms * 1.1}
          strokeDasharray={state === CompanionState.Thinking ? "4 4" : undefined}
          aria-hidden="true"
        />
      ) : null}

      {/* Dual theme-matched @2x transparent Male 6-Winged Marble Angel artwork */}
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

      {/* Warm incandescent solar ember luminance centered over the held icosahedron */}
      <circle
        className="px-angel-ember"
        data-layer="solar-core"
        cx="50"
        cy="56"
        r="13"
        fill={`url(#${emberGradId})`}
        aria-hidden="true"
      />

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
