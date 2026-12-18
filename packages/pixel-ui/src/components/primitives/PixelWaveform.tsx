import { useEffect, useState } from "react";
import { CompanionState } from "../../types";

export interface PixelWaveformProps {
  rms: number;
  state: CompanionState;
  label?: string;
}

const WEIGHTS = [
  0.22, 0.34, 0.46, 0.60, 0.74, 0.86, 0.96, 1.0, 0.92,
  0.92, 1.0, 0.96, 0.86, 0.74, 0.60, 0.46, 0.34, 0.22,
] as const;

export function PixelWaveform({
  rms,
  state,
  label = "Voice waveform",
}: PixelWaveformProps) {
  const [tick, setTick] = useState(0);
  const clamped = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const active =
    state === CompanionState.Listening
    || state === CompanionState.Speaking
    || state === CompanionState.Thinking;

  useEffect(() => {
    if (typeof window === "undefined") return;
    if (typeof window.matchMedia === "function"
      && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      return;
    }
    const intervalMs = active ? 90 : 280;
    const timer = window.setInterval(() => {
      setTick((prev) => (prev + 1) % 18);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [active]);

  return (
    <div
      className={`px-waveform px-waveform--${state}`}
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(clamped * 100)}
      data-waveform-state={state}
    >
      {WEIGHTS.map((weight, idx) => {
        const ripple = Math.sin((idx + tick * 0.85) * 0.75) * 0.5 + 0.5;
        let level: number;
        if (state === CompanionState.Thinking) {
          const distance = Math.abs(idx - tick);
          const scan = Math.max(0.22, 1 - distance * 0.16);
          level = scan * 0.85;
        } else if (state === CompanionState.Listening || state === CompanionState.Speaking) {
          level = Math.max(0.24, Math.min(1, clamped * 0.85 + ripple * 0.35)) * weight;
        } else if (state === CompanionState.Alert) {
          level = (0.35 + ripple * 0.45) * weight;
        } else {
          // Gentle living pixel breathing shimmer in resting Idle state
          level = (0.14 + ripple * 0.22) * weight;
        }

        const heightPx = Math.max(4, Math.min(30, Math.round((level * 30) / 2) * 2));
        return (
          <span
            key={idx}
            className="px-waveform-bar"
            style={{ height: `${heightPx}px` }}
            data-active={active ? "true" : "false"}
          />
        );
      })}
    </div>
  );
}
