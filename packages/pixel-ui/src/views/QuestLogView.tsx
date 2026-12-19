import { useCallback, useEffect, useState, type FormEvent } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  GoalDomain,
  GoalLevel,
  PixelIconName,
  type CoachMorningFocus,
  type CoachRhythmSnapshot,
  type GoalDashboardStats,
  type GoalNode,
  type GuardianOpportunity,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "../components/primitives";

export interface QuestLogViewProps {
  bridge: SeraphHostBridge;
  onStartCheckInInSanctum: (prompt: string) => Promise<void>;
}

const GOAL_LEVEL_LABELS: Readonly<Record<GoalLevel, string>> = {
  [GoalLevel.Vision]: "Vision",
  [GoalLevel.Annual]: "Annual",
  [GoalLevel.Quarterly]: "Quarterly",
  [GoalLevel.Monthly]: "Monthly",
  [GoalLevel.Weekly]: "Weekly",
  [GoalLevel.Daily]: "Daily",
};

const GOAL_DOMAIN_LABELS: Readonly<Record<GoalDomain, string>> = {
  [GoalDomain.Productivity]: "Productivity",
  [GoalDomain.Performance]: "Performance",
  [GoalDomain.Health]: "Health",
  [GoalDomain.Influence]: "Influence",
  [GoalDomain.Growth]: "Growth",
};

function makeIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function renderGoalTree(
  nodes: GoalNode[],
  onToggleStatus: (goal: GoalNode) => Promise<void>,
): React.ReactNode {
  return (
    <ul className="px-list">
      {nodes.map((goal) => {
        const progressLabel =
          typeof goal.progress === "number" && Number.isFinite(goal.progress)
            ? ` (${Math.round(goal.progress)}%)`
            : "";
        return (
          <li key={goal.id} className="px-list-item">
            <div className="px-row-between">
              <div>
                <strong>{goal.title}</strong>{" "}
                <span className="px-label">[{goal.level} / {goal.domain}]</span>
              </div>
              <div className="px-row-gap">
                <PixelBadge
                  tone={goal.status === "completed" ? BadgeTone.Ready : BadgeTone.Working}
                >
                  {goal.status}{progressLabel}
                </PixelBadge>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => void onToggleStatus(goal)}
                >
                  <PixelIcon name={PixelIconName.Check} />
                  <span>{goal.status === "completed" ? "Reopen" : "Complete"}</span>
                </PixelButton>
              </div>
            </div>
            {Array.isArray(goal.children) && goal.children.length > 0
              ? renderGoalTree(goal.children, onToggleStatus)
              : null}
          </li>
        );
      })}
    </ul>
  );
}

export function QuestLogView({ bridge, onStartCheckInInSanctum }: QuestLogViewProps) {
  const [goals, setGoals] = useState<GoalNode[]>([]);
  const [dashboard, setDashboard] = useState<GoalDashboardStats | null>(null);
  const [opportunities, setOpportunities] = useState<GuardianOpportunity[]>([]);
  const [rhythm, setRhythm] = useState<CoachRhythmSnapshot | null>(null);
  const [morningFocus, setMorningFocus] = useState<CoachMorningFocus | null>(null);
  const [newGoalTitle, setNewGoalTitle] = useState("");
  const [newGoalLevel, setNewGoalLevel] = useState<GoalLevel>(GoalLevel.Weekly);
  const [newGoalDomain, setNewGoalDomain] = useState<GoalDomain>(GoalDomain.Productivity);
  const [loading, setLoading] = useState(true);
  const [mobileScopeNote, setMobileScopeNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadQuestLog = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const mobilePaired = await isMobilePairingActive(bridge);
      if (mobilePaired) {
        setMobileScopeNote(
          "Full goal tree and guardian queue are available on desktop/web; Coach rhythm and check-ins are active on paired mobile.",
        );
        const [rhythmRes, focusRes] = await Promise.allSettled([
          bridge.apiFetch("/api/coach/journal/rhythm", { cache: "no-store" }),
          bridge.apiFetch("/api/coach/journal/checkins/morning/focus", { cache: "no-store" }),
        ]);
        if (rhythmRes.status === "fulfilled" && rhythmRes.value.ok) {
          setRhythm((await rhythmRes.value.json()) as CoachRhythmSnapshot);
        }
        if (focusRes.status === "fulfilled" && focusRes.value.ok) {
          setMorningFocus((await focusRes.value.json()) as CoachMorningFocus | null);
        }
        const mobileResults = [rhythmRes, focusRes];
        if (mobileResults.every((r) => r.status === "rejected" || !r.value.ok)) {
          const authFailed = mobileResults.some(
            (r) => r.status === "fulfilled" && (r.value.status === 401 || r.value.status === 403),
          );
          setError(
            authFailed
              ? "Tailscale pairing expired or rejected when loading Coach rhythm."
              : "Failed to refresh Coach rhythm on paired mobile.",
          );
        }
        return;
      }

      setMobileScopeNote(null);
      const results = await Promise.allSettled([
        bridge.apiFetch("/api/goals/tree", { cache: "no-store" }),
        bridge.apiFetch("/api/goals/dashboard", { cache: "no-store" }),
        bridge.apiFetch("/api/guardian/opportunities?limit=10", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/rhythm", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/checkins/morning/focus", { cache: "no-store" }),
      ]);
      const [treeRes, dashRes, oppRes, rhythmRes, focusRes] = results;
      if (results.every((r) => r.status === "rejected" || !r.value.ok)) {
        const authFailed = results.some(
          (r) => r.status === "fulfilled" && (r.value.status === 401 || r.value.status === 403),
        );
        setError(
          authFailed
            ? "Operator sign-in required to load Quest Log."
            : "Failed to refresh Quest Log state.",
        );
        return;
      }
      if (treeRes.status === "fulfilled" && treeRes.value.ok) {
        const treeData: unknown = await treeRes.value.json();
        setGoals(Array.isArray(treeData) ? (treeData as GoalNode[]) : []);
      }
      if (dashRes.status === "fulfilled" && dashRes.value.ok) {
        setDashboard((await dashRes.value.json()) as GoalDashboardStats);
      }
      if (oppRes.status === "fulfilled" && oppRes.value.ok) {
        const oppData: unknown = await oppRes.value.json();
        if (Array.isArray(oppData)) {
          setOpportunities(oppData as GuardianOpportunity[]);
        } else if (oppData && typeof oppData === "object") {
          const obj = oppData as { opportunities?: unknown; items?: unknown };
          const list = Array.isArray(obj.opportunities)
            ? obj.opportunities
            : Array.isArray(obj.items)
              ? obj.items
              : [];
          setOpportunities(list as GuardianOpportunity[]);
        }
      }
      if (rhythmRes.status === "fulfilled" && rhythmRes.value.ok) {
        setRhythm((await rhythmRes.value.json()) as CoachRhythmSnapshot);
      }
      if (focusRes.status === "fulfilled" && focusRes.value.ok) {
        setMorningFocus((await focusRes.value.json()) as CoachMorningFocus | null);
      }
    } catch {
      setError("Failed to refresh Quest Log state.");
    } finally {
      setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    void loadQuestLog();
  }, [loadQuestLog]);

  const handleCreateGoal = async (event: FormEvent) => {
    event.preventDefault();
    const title = newGoalTitle.trim();
    if (!title) return;
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/goals", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title,
          level: newGoalLevel,
          domain: newGoalDomain,
        }),
      });
      if (!resp.ok) {
        setError(`Could not create quest (${resp.status}).`);
        return;
      }
      setNewGoalTitle("");
      await loadQuestLog();
    } catch {
      setError("Could not create quest due to network error.");
    }
  };

  const handleToggleGoalStatus = async (goal: GoalNode) => {
    setError(null);
    try {
      const nextStatus = goal.status === "completed" ? "active" : "completed";
      const resp = await bridge.apiFetch(`/api/goals/${encodeURIComponent(goal.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: nextStatus }),
      });
      if (!resp.ok) {
        setError(`Could not update quest (${resp.status}).`);
        return;
      }
      await loadQuestLog();
    } catch {
      setError("Could not update quest status.");
    }
  };

  const handleOpportunityAction = async (opp: GuardianOpportunity, action: "plan" | "cancel") => {
    if (typeof opp.revision !== "number") {
      setError("Opportunity revision unavailable; refresh Quest Log and try again.");
      return;
    }
    if (action === "plan" && typeof opp.goal_revision !== "number") {
      setError("Goal revision unavailable to plan this opportunity.");
      return;
    }
    setError(null);
    const body =
      action === "plan"
        ? {
            expected_opportunity_revision: opp.revision,
            expected_goal_revision: opp.goal_revision,
            idempotency_key: makeIdempotencyKey(),
          }
        : {
            expected_opportunity_revision: opp.revision,
            idempotency_key: makeIdempotencyKey(),
          };
    try {
      const resp = await bridge.apiFetch(
        `/api/guardian/opportunities/${encodeURIComponent(opp.id)}/${action}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      if (!resp.ok) {
        setError(`Could not ${action} opportunity (${resp.status}).`);
        return;
      }
      await loadQuestLog();
    } catch {
      setError(`Could not ${action} opportunity due to network error.`);
    }
  };

  const handleCheckIn = async () => {
    setError(null);
    try {
      await onStartCheckInInSanctum("Let's do a quick Coach check-in on my active quests and focus.");
    } catch {
      setError("Could not start check-in in Sanctum.");
    }
  };

  return (
    <div className="px-panel-grid" data-testid="quest-log-view">
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h2 className="px-title">Quest Log</h2>
          <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadQuestLog()}>
            <PixelIcon name={PixelIconName.Refresh} />
            <span>Refresh</span>
          </PixelButton>
        </div>
        {dashboard ? (
          <div className="px-row-gap">
            <PixelBadge tone={BadgeTone.Working}>
              Active: {dashboard.active_count ?? goals.length}
            </PixelBadge>
            <PixelBadge tone={BadgeTone.Ready}>
              Completed: {dashboard.completed_count ?? 0}
            </PixelBadge>
          </div>
        ) : null}
        {mobileScopeNote ? (
          <div className="px-muted" data-testid="quest-mobile-scope-note">{mobileScopeNote}</div>
        ) : null}
        {error ? <div className="px-muted">{error}</div> : null}

        {!mobileScopeNote ? (
          <>
            <form onSubmit={(e) => void handleCreateGoal(e)} className="px-composer-row">
              <input
                type="text"
                className="px-input"
                aria-label="New Quest Title"
                placeholder="Add a quest / goal..."
                value={newGoalTitle}
                onChange={(e) => setNewGoalTitle(e.target.value)}
              />
              <select
                className="px-select"
                aria-label="Quest Level"
                style={{ maxWidth: "120px" }}
                value={newGoalLevel}
                onChange={(e) => setNewGoalLevel(e.target.value as GoalLevel)}
              >
                {(Object.values(GoalLevel) as GoalLevel[]).map((lvl) => (
                  <option key={lvl} value={lvl}>
                    {GOAL_LEVEL_LABELS[lvl]}
                  </option>
                ))}
              </select>
              <select
                className="px-select"
                aria-label="Quest Domain"
                style={{ maxWidth: "140px" }}
                value={newGoalDomain}
                onChange={(e) => setNewGoalDomain(e.target.value as GoalDomain)}
              >
                {(Object.values(GoalDomain) as GoalDomain[]).map((dom) => (
                  <option key={dom} value={dom}>
                    {GOAL_DOMAIN_LABELS[dom]}
                  </option>
                ))}
              </select>
              <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={!newGoalTitle.trim()}>
                <PixelIcon name={PixelIconName.Plus} />
                <span>Add</span>
              </PixelButton>
            </form>

            {loading && goals.length === 0 ? (
              <div className="px-muted">Loading quests...</div>
            ) : goals.length === 0 ? (
              <div className="px-muted">No quests tracked yet.</div>
            ) : (
              renderGoalTree(goals, handleToggleGoalStatus)
            )}
          </>
        ) : null}
      </PixelFrame>

      <div className="px-sidebar-stack">
        <PixelFrame className="px-card">
          <h3 className="px-title">Coach Check-Ins</h3>
          <div className="px-muted">
            Check-ins happen directly inside the single Sanctum thread — no separate Coach chat window.
          </div>
          {rhythm ? (
            <div className="px-row-gap">
              <PixelBadge tone={rhythm.paused ? BadgeTone.Off : BadgeTone.Ready}>
                {rhythm.paused ? "Rhythm Paused" : "Rhythm Active"}
              </PixelBadge>
              {rhythm.morning_checkin_time ? (
                <PixelBadge tone={BadgeTone.Working}>
                  Morning: {rhythm.morning_checkin_time}
                </PixelBadge>
              ) : null}
            </div>
          ) : null}
          {morningFocus?.headline || morningFocus?.focus || morningFocus?.summary ? (
            <div className="px-list-item">
              <span className="px-label">Morning Focus</span>
              <div>{morningFocus.headline || morningFocus.focus || morningFocus.summary}</div>
            </div>
          ) : null}
          <div className="px-row-gap">
            <PixelButton variant={ButtonVariant.Primary} onClick={() => void handleCheckIn()}>
              <PixelIcon name={PixelIconName.Spark} />
              <span>Start Check-In in Sanctum</span>
            </PixelButton>
          </div>
        </PixelFrame>

        <PixelFrame className="px-card">
          <h3 className="px-title">Guardian Opportunities</h3>
          {opportunities.length === 0 ? (
            <div className="px-muted">No pending proactive opportunities.</div>
          ) : (
            <ul className="px-list">
              {opportunities.map((opp) => (
                <li key={opp.id} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{opp.title || opp.id}</strong>
                    <PixelBadge tone={BadgeTone.NeedsYou}>{opp.status}</PixelBadge>
                  </div>
                  {opp.summary ? <div className="px-muted">{opp.summary}</div> : null}
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={typeof opp.revision !== "number" || typeof opp.goal_revision !== "number"}
                      onClick={() => void handleOpportunityAction(opp, "plan")}
                    >
                      <span>Plan</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Ghost}
                      disabled={typeof opp.revision !== "number"}
                      onClick={() => void handleOpportunityAction(opp, "cancel")}
                    >
                      <span>Dismiss</span>
                    </PixelButton>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </PixelFrame>
      </div>
    </div>
  );
}
