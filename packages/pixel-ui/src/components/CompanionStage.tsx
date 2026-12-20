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
  connected?: boolean;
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
  connected = true,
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
  const trimmedRuntimeLabel = runtimeLabel?.trim() ?? "";
  const isActiveVoiceOrBusy =
    state === CompanionState.Listening
    || state === CompanionState.Thinking
    || state === CompanionState.Speaking;
  const statusBadge: { tone: BadgeTone; label: string } =
    state === CompanionState.Alert || approvalsCount > 0
      ? { tone: BadgeTone.NeedsYou, label: COMPANION_STATE_LABELS[CompanionState.Alert] }
      : !connected
        ? { tone: BadgeTone.Blocked, label: "Offline" }
        : isActiveVoiceOrBusy
          ? { tone: STATE_BADGE_TONE[state], label: COMPANION_STATE_LABELS[state] }
          : runtimeReady === false
            ? { tone: BadgeTone.NeedsYou, label: trimmedRuntimeLabel || "Setup Needed" }
            : { tone: BadgeTone.Ready, label: COMPANION_STATE_LABELS[CompanionState.Idle] };
  const runtimeTone = runtimeReady === true
    ? BadgeTone.Ready
    : runtimeReady === false
      ? BadgeTone.NeedsYou
      : BadgeTone.Off;
  const showSecondaryRuntimeBadge =
    trimmedRuntimeLabel.length > 0
    && trimmedRuntimeLabel.toLowerCase() !== statusBadge.label.toLowerCase()
    && !(
      statusBadge.label === "Offline"
      && trimmedRuntimeLabel.toLowerCase().includes("offline")
    )
    && !(
      statusBadge.label === COMPANION_STATE_LABELS[CompanionState.Idle]
      && trimmedRuntimeLabel.toLowerCase() === "seraph ready"
    );

  return (
    <PixelFrame
      variant={FrameVariant.Primary}
      className={`px-companion-stage ${className}`.trim()}
      data-testid="companion-stage"
      data-state={state}
      data-connected={connected ? "true" : "false"}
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
            <span data-testid="companion-status-badge">
              <PixelBadge tone={statusBadge.tone}>
                {statusBadge.label}
              </PixelBadge>
            </span>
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

      {showSecondaryRuntimeBadge || approvalsCount > 0 ? (
        <div className="px-companion-stage-badges">
          {showSecondaryRuntimeBadge ? (
            <PixelBadge tone={runtimeTone} className="px-companion-stage-runtime">
              {trimmedRuntimeLabel}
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
