import { CompanionState } from "../../types";
import { AnimatedPixelSeraph } from "./AnimatedPixelSeraph";

export interface CompanionPortraitProps {
  state: CompanionState;
  rms?: number;
  size?: 48 | 56 | 64 | 96 | 128;
  className?: string;
}

const STATE_LABEL: Record<CompanionState, string> = {
  [CompanionState.Idle]: "Ready",
  [CompanionState.Listening]: "Listening",
  [CompanionState.Thinking]: "Thinking",
  [CompanionState.Speaking]: "Speaking",
  [CompanionState.Alert]: "Needs You",
};

export function CompanionPortrait({
  state,
  rms = 0,
  size = 128,
  className = "",
}: CompanionPortraitProps) {
  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  // Quantize RMS lift to 2px pixel steps so the portrait never blurs off-grid.
  const rmsLiftPx =
    state === CompanionState.Listening || state === CompanionState.Speaking
      ? Math.round(clampedRms * 3) * 2
      : 0;

  return (
    <div
      className={`px-portrait-motion--${state} ${className}`.trim()}
      data-companion-state={state}
      style={{
        width: `${size}px`,
        height: `${size}px`,
        transform: rmsLiftPx > 0 ? `translateY(-${rmsLiftPx}px)` : undefined,
      }}
    >
      <AnimatedPixelSeraph
        state={state}
        rms={clampedRms}
        size={size}
        label={`Seraph companion (${STATE_LABEL[state]})`}
      />
    </div>
  );
}

export { STATE_LABEL as COMPANION_STATE_LABELS };
