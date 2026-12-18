import { PIXEL_SPRITES } from "../../assets";
import { CompanionState } from "../../types";

export interface CompanionPortraitProps {
  state: CompanionState;
  rms?: number;
  size?: 64 | 128;
  className?: string;
}

const STATE_LABEL: Record<CompanionState, string> = {
  [CompanionState.Idle]: "Ready",
  [CompanionState.Listening]: "Listening",
  [CompanionState.Thinking]: "Thinking",
  [CompanionState.Speaking]: "Speaking",
  [CompanionState.Alert]: "Needs You",
};

const STATE_SPRITE: Record<CompanionState, string> = {
  [CompanionState.Idle]: PIXEL_SPRITES.idle,
  [CompanionState.Listening]: PIXEL_SPRITES.active,
  [CompanionState.Thinking]: PIXEL_SPRITES.active,
  [CompanionState.Speaking]: PIXEL_SPRITES.active,
  [CompanionState.Alert]: PIXEL_SPRITES.alert,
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
      <img
        src={STATE_SPRITE[state]}
        alt={`Seraph companion (${STATE_LABEL[state]})`}
        width={size}
        height={size}
        className="px-sprite"
        style={{ width: `${size}px`, height: `${size}px` }}
      />
    </div>
  );
}

export { STATE_LABEL as COMPANION_STATE_LABELS };
