import { BadgeTone, ButtonVariant, CompanionState, FrameVariant } from "../types";
import {
  COMPANION_STATE_LABELS,
  CompanionPortrait,
  PixelBadge,
  PixelButton,
  PixelFrame,
} from "./primitives";

export interface CompanionStageProps {
  state: CompanionState;
  rms?: number;
  activityLabel: string;
  pendingApprovalsCount?: number;
  runtimeLabel?: string;
  runtimeReady?: boolean;
  paused?: boolean;
  onOpenSystemMap?: () => void;
  className?: string;
}

const STATE_BADGE_TONE: Record<CompanionState, BadgeTone> = {
  [CompanionState.Idle]: BadgeTone.Ready,
  [CompanionState.Listening]: BadgeTone.Working,
  [CompanionState.Thinking]: BadgeTone.Working,
  [CompanionState.Speaking]: BadgeTone.Working,
  [CompanionState.Alert]: BadgeTone.NeedsYou,
};

export function CompanionStage({
  state,
  rms = 0,
  activityLabel,
  pendingApprovalsCount = 0,
  runtimeLabel,
  runtimeReady,
  paused = false,
  onOpenSystemMap,
  className = "",
}: CompanionStageProps) {
  const approvalsCount = Number.isFinite(pendingApprovalsCount)
    ? Math.max(0, Math.floor(pendingApprovalsCount))
    : 0;
  const approvalsLabel = `${approvalsCount} approval${approvalsCount === 1 ? "" : "s"} pending`;
  const runtimeTone = runtimeReady === true
    ? BadgeTone.Ready
    : runtimeReady === false
      ? BadgeTone.NeedsYou
      : BadgeTone.Off;

  return (
    <PixelFrame
      variant={FrameVariant.Primary}
      className={`px-companion-stage ${className}`.trim()}
      data-testid="companion-stage"
      data-state={state}
      data-paused={paused ? "true" : "false"}
      aria-label="Seraph companion stage"
    >
      <div className="px-companion-stage-hero">
        <div className="px-companion-stage-portrait">
          <CompanionPortrait
            state={state}
            rms={rms}
            size={64}
            walkRangePx={0}
            showGroundShadow={false}
            showHalo={true}
            paused={paused}
          />
        </div>
        <div className="px-companion-stage-meta">
          <div className="px-companion-stage-heading">
            <span className="px-title px-companion-stage-name">Seraph</span>
            <PixelBadge tone={STATE_BADGE_TONE[state]}>
              {COMPANION_STATE_LABELS[state]}
            </PixelBadge>
          </div>
          <div
            className="px-companion-activity-pill"
            data-testid="companion-activity-pill"
            role="status"
            aria-live="polite"
          >
            {activityLabel}
          </div>
        </div>
      </div>

      {runtimeLabel || approvalsCount > 0 ? (
        <div className="px-companion-stage-badges">
          {runtimeLabel ? (
            <PixelBadge tone={runtimeTone} className="px-companion-stage-runtime">
              {runtimeLabel}
            </PixelBadge>
          ) : null}
          {approvalsCount > 0 ? (
            <span data-testid="companion-approvals-badge" className="px-companion-stage-approvals">
              <PixelBadge tone={BadgeTone.NeedsYou}>{approvalsLabel}</PixelBadge>
            </span>
          ) : null}
        </div>
      ) : null}

      {onOpenSystemMap ? (
        <div className="px-companion-stage-actions">
          <PixelButton
            variant={ButtonVariant.Secondary}
            data-testid="open-system-map-btn"
            onClick={onOpenSystemMap}
          >
            <span>Open System Map</span>
          </PixelButton>
        </div>
      ) : null}
    </PixelFrame>
  );
}
