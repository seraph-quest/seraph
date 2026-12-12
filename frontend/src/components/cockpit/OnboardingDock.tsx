// Onboarding dock banner of the cockpit (#1516): split out of CockpitView so it
// re-renders only when its own props change. Behaviour and DOM are unchanged.
import { Button } from "../ui";

export interface OnboardingDockProps {
  /** null = not yet known, true = onboarding finished, false = onboarding still active. */
  onboardingCompleted: boolean | null;
  /** Whether a skip-onboarding callback is wired; mirrors CockpitView's optional onSkipOnboarding prop. */
  canSkipOnboarding: boolean;
  noticeDismissed: boolean;
  actionStatus: string | null;
  onSkip: () => void;
  onDismissNotice: () => void;
}

export function OnboardingDock({
  onboardingCompleted,
  canSkipOnboarding,
  noticeDismissed,
  actionStatus,
  onSkip,
  onDismissNotice,
}: OnboardingDockProps) {
  if (onboardingCompleted === false && canSkipOnboarding && !noticeDismissed) {
    return (
      <div className="cockpit-dock-banner" role="group" aria-label="Onboarding actions">
        <span className="cockpit-dock-banner-text">Seraph is asking a few questions to get to know you.</span>
        <Button size="compact" onClick={onSkip}>
          Skip onboarding
        </Button>
        <Button
          variant="quiet"
          size="compact"
          iconOnly
          className="cockpit-dock-banner-dismiss"
          aria-label="Dismiss onboarding notice"
          title="Hide this notice. Skip onboarding stays in the More menu."
          onClick={onDismissNotice}
        >
          ×
        </Button>
        {actionStatus && <span className="cockpit-onboarding-status" role="status">{actionStatus}</span>}
      </div>
    );
  }
  if (actionStatus) {
    return (
      <div className="cockpit-dock-banner" role="status">
        {actionStatus}
      </div>
    );
  }
  return null;
}