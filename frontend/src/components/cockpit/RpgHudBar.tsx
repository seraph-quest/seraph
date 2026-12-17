import { pendingApprovalCountLabel } from "./cockpitConstants";
import type { SeraphPresenceState } from "./seraphPresence";

export interface RpgHudDomainStat {
  active: number;
  completed: number;
  total: number;
  progress: number;
}

export interface RpgHudDashboard {
  domains?: Record<string, RpgHudDomainStat>;
  active_count: number;
  completed_count: number;
  total_count?: number;
}

export interface RpgHudBarProps {
  presenceState: SeraphPresenceState;
  activityLabel: string;
  activityDetail: string;
  routeLabel: string;
  dashboard: RpgHudDashboard | null;
  fallbackActiveCount?: number;
  pendingApprovalsCount?: number;
  onOpenStatus?: () => void;
  onOpenGoals?: () => void;
  onOpenApprovals?: () => void;
}

export interface QuestHudProgress {
  level: number;
  completed: number;
  active: number;
  xpInLevel: number;
  xpNeeded: 3;
  xpPct: number;
}

type RpgHudStatusBadge = {
  label: "CASTING" | "ALERT" | "OFFLINE" | "READY";
  toneClass: "casting" | "alert" | "offline" | "ready";
};

const RPG_HUD_DOMAINS = [
  { key: "productivity", code: "PRD", label: "Productivity" },
  { key: "performance", code: "PRF", label: "Performance" },
  { key: "health", code: "HLT", label: "Health" },
  { key: "influence", code: "INF", label: "Influence" },
  { key: "growth", code: "GRW", label: "Growth" },
] as const;

const XP_PER_LEVEL = 3 as const;

const PORTRAIT_BY_STATE: Record<SeraphPresenceState, string> = {
  thinking: "/pixel/seraph-active.png",
  tool_use: "/pixel/seraph-active.png",
  responding: "/pixel/seraph-active.png",
  approval_wait: "/pixel/seraph-alert.png",
  error: "/pixel/seraph-alert.png",
  offline: "/pixel/seraph-alert.png",
  proactive: "/pixel/seraph-alert.png",
  idle: "/pixel/seraph-idle.png",
};

const BADGE_BY_STATE: Record<SeraphPresenceState, RpgHudStatusBadge> = {
  thinking: { label: "CASTING", toneClass: "casting" },
  tool_use: { label: "CASTING", toneClass: "casting" },
  responding: { label: "CASTING", toneClass: "casting" },
  approval_wait: { label: "ALERT", toneClass: "alert" },
  error: { label: "ALERT", toneClass: "alert" },
  proactive: { label: "ALERT", toneClass: "alert" },
  offline: { label: "OFFLINE", toneClass: "offline" },
  idle: { label: "READY", toneClass: "ready" },
};

/** Resolve the pixel-art portrait asset path for a given guardian presence state. */
export function seraphPortraitSrc(state: SeraphPresenceState): string {
  return PORTRAIT_BY_STATE[state];
}

/** Derive RPG level and segmented XP progress from quest dashboard counts. */
export function computeQuestHudProgress(
  dashboard: RpgHudDashboard | null,
  fallbackActiveCount = 0,
): QuestHudProgress {
  const completed = Math.max(0, dashboard?.completed_count ?? 0);
  const active = Math.max(0, dashboard?.active_count ?? fallbackActiveCount);
  const level = 1 + Math.floor(completed / XP_PER_LEVEL);
  const xpInLevel = completed % XP_PER_LEVEL;
  const xpPct = Math.round((xpInLevel / XP_PER_LEVEL) * 100);

  return {
    level,
    completed,
    active,
    xpInLevel,
    xpNeeded: XP_PER_LEVEL,
    xpPct,
  };
}

/** Compact pixel-art RPG HUD bar showing guardian status, quest XP, and approvals. */
export function RpgHudBar({
  presenceState,
  activityLabel,
  activityDetail,
  routeLabel,
  dashboard,
  fallbackActiveCount = 0,
  pendingApprovalsCount = 0,
  onOpenStatus,
  onOpenGoals,
  onOpenApprovals,
}: RpgHudBarProps) {
  const badge = BADGE_BY_STATE[presenceState];
  const progress = computeQuestHudProgress(dashboard, fallbackActiveCount);
  const domainStats = dashboard?.domains
    ? RPG_HUD_DOMAINS.flatMap((domain) => {
        const stat = dashboard.domains?.[domain.key];
        return stat ? [{ ...domain, stat }] : [];
      }).slice(0, 5)
    : [];

  return (
    <section className="rpg-hud-bar" aria-label="Guardian HUD" data-testid="rpg-hud-bar">
      <button
        type="button"
        className="rpg-hud-status-btn"
        data-hud-status-trigger="true"
        onClick={onOpenStatus}
        title={activityDetail}
        aria-label={`Guardian status: ${activityLabel}`}
      >
        <span className="rpg-hud-portrait-frame">
          <img
            src={seraphPortraitSrc(presenceState)}
            alt={`Seraph guardian portrait (${presenceState})`}
            className="rpg-hud-portrait-img"
            data-testid="rpg-hud-portrait"
            width={48}
            height={48}
          />
        </span>
        <span className="rpg-hud-guardian-meta">
          <span className="rpg-hud-guardian-row">
            <span className={`rpg-hud-badge rpg-hud-badge--${badge.toneClass}`}>{badge.label}</span>
            <span className="rpg-hud-activity">{activityLabel}</span>
          </span>
          <span className="rpg-hud-route" data-testid="rpg-hud-route">
            {routeLabel}
          </span>
        </span>
      </button>

      <div className="rpg-hud-quest-cluster">
        <button
          type="button"
          className="rpg-hud-xp-btn"
          data-testid="rpg-hud-xp"
          onClick={onOpenGoals}
        >
          <span className="rpg-hud-xp-summary">
            <span className="rpg-hud-xp-header">
              <span className="rpg-hud-level">LVL {progress.level}</span>
              <span className="rpg-hud-counts">
                {progress.completed} cleared · {progress.active} active quests
              </span>
            </span>
            <span
              className="rpg-xp-track"
              role="progressbar"
              aria-valuenow={progress.xpInLevel}
              aria-valuemin={0}
              aria-valuemax={progress.xpNeeded}
              aria-label={`Quest level ${progress.level}: ${progress.xpInLevel} of ${progress.xpNeeded} quests toward next level`}
            >
              <span className="rpg-xp-fill" style={{ width: `${progress.xpPct}%` }} />
              <span className="rpg-xp-segments" aria-hidden="true">
                <span className="rpg-xp-segment" />
                <span className="rpg-xp-segment" />
                <span className="rpg-xp-segment" />
              </span>
            </span>
          </span>

          {domainStats.length > 0 ? (
            <span className="rpg-domain-pips" aria-label="Quest domains">
              {domainStats.map(({ key, code, label, stat }) => (
                <span
                  key={key}
                  className="rpg-domain-pip"
                  data-testid={`rpg-domain-pip-${key}`}
                  data-domain={key}
                  title={`${label}: ${stat.completed}/${stat.total} cleared (${stat.active} active)`}
                >
                  <span className="rpg-domain-pip-code">{code}</span>
                  <span className="rpg-domain-pip-count">
                    {stat.completed}/{stat.total}
                  </span>
                </span>
              ))}
            </span>
          ) : null}
        </button>

        {pendingApprovalsCount > 0 ? (
          <button
            type="button"
            className="rpg-hud-approvals-btn"
            onClick={onOpenApprovals}
            data-testid="rpg-hud-approvals"
          >
            {pendingApprovalCountLabel(pendingApprovalsCount)} pending approval{pendingApprovalsCount === 1 ? "" : "s"}
          </button>
        ) : null}
      </div>
    </section>
  );
}
