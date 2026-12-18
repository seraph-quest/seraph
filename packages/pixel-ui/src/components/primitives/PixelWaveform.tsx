import { CompanionState } from "../../types";

export interface PixelWaveformProps {
  rms: number;
  state: CompanionState;
  label?: string;
}

const WEIGHTS = [0.28, 0.42, 0.56, 0.72, 0.85, 0.94, 1.0, 0.92, 0.92, 1.0, 0.94, 0.85, 0.72, 0.56, 0.42, 0.28] as const;

export function PixelWaveform({
  rms,
  state,
  label = "Voice waveform",
}: PixelWaveformProps) {
  const clamped = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const active =
    state === CompanionState.Listening
    || state === CompanionState.Speaking
    || state === CompanionState.Thinking;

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
        const base = active ? Math.max(0.18, clamped) : 0.12;
        const heightPx = Math.max(4, Math.min(28, Math.round((base * weight * 28) / 2) * 2));
        return (
          <span
            key={idx}
            className="px-waveform-bar"
            style={{
              height: `${heightPx}px`,
              animationDelay: `${(idx % 6) * 60}ms`,
            }}
            data-active={active ? "true" : "false"}
          />
        );
      })}
    </div>
  );
}
