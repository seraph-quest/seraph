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
    if (!active) {
      setTick(0);
      return;
    }
    if (typeof window === "undefined") return;
    if (typeof window.matchMedia === "function"
      && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      return;
    }
    const timer = window.setInterval(() => {
      setTick((prev) => (prev + 1) % 18);
    }, 90);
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
        let level = 0;
        if (state === CompanionState.Thinking) {
          const distance = Math.abs(idx - tick);
          const scan = Math.max(0.22, 1 - distance * 0.16);
          level = scan * 0.82;
        } else if (state === CompanionState.Listening) {
          // Respond strictly to live microphone RMS (stay flat when silent / not capturing).
          level = clamped > 0.01 ? clamped * (0.7 + ripple * 0.3) * weight : 0;
        } else if (state === CompanionState.Speaking) {
          level = (clamped > 0.01 ? clamped * 0.85 : 0.25) * (0.65 + ripple * 0.35) * weight;
        } else {
          // Resting Idle & Alert: completely flat, still baseline (zero fake motion).
          level = 0;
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
