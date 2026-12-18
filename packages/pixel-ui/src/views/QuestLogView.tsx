import { useCallback, useEffect, useState, type FormEvent } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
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

function renderGoalTree(
  nodes: GoalNode[],
  onToggleStatus: (goal: GoalNode) => Promise<void>,
): React.ReactNode {
  return (
    <ul className="px-list">
      {nodes.map((goal) => (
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
                {goal.status} ({Math.round(goal.progress)}%)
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
      ))}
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
  const [newGoalDomain, setNewGoalDomain] = useState("work");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadQuestLog = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [treeResp, dashResp, oppResp, rhythmResp, focusResp] = await Promise.all([
        bridge.apiFetch("/api/goals/tree", { cache: "no-store" }),
        bridge.apiFetch("/api/goals/dashboard", { cache: "no-store" }),
        bridge.apiFetch("/api/guardian/opportunities?limit=10", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/rhythm", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/checkins/morning/focus", { cache: "no-store" }),
      ]);
      if (treeResp.ok) {
        const treeData: unknown = await treeResp.json();
        setGoals(Array.isArray(treeData) ? (treeData as GoalNode[]) : []);
      }
      if (dashResp.ok) {
        setDashboard((await dashResp.json()) as GoalDashboardStats);
      }
      if (oppResp.ok) {
        const oppData: unknown = await oppResp.json();
        if (Array.isArray(oppData)) {
          setOpportunities(oppData as GuardianOpportunity[]);
        } else if (oppData && typeof oppData === "object" && Array.isArray((oppData as { items?: unknown }).items)) {
          setOpportunities((oppData as { items: GuardianOpportunity[] }).items);
        }
      }
      if (rhythmResp.ok) {
        setRhythm((await rhythmResp.json()) as CoachRhythmSnapshot);
      }
      if (focusResp.ok) {
        setMorningFocus((await focusResp.json()) as CoachMorningFocus | null);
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
          level: "short_term",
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
    const nextStatus = goal.status === "completed" ? "active" : "completed";
    const resp = await bridge.apiFetch(`/api/goals/${encodeURIComponent(goal.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: nextStatus }),
    });
    if (resp.ok) {
      await loadQuestLog();
    }
  };

  const handleOpportunityAction = async (id: string, action: "plan" | "cancel") => {
    const resp = await bridge.apiFetch(
      `/api/guardian/opportunities/${encodeURIComponent(id)}/${action}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      },
    );
    if (resp.ok) {
      await loadQuestLog();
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
        {error ? <div className="px-muted">{error}</div> : null}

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
            aria-label="Quest Domain"
            style={{ maxWidth: "130px" }}
            value={newGoalDomain}
            onChange={(e) => setNewGoalDomain(e.target.value)}
          >
            <option value="work">Work</option>
            <option value="health">Health</option>
            <option value="learning">Learning</option>
            <option value="personal">Personal</option>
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
            <PixelButton
              variant={ButtonVariant.Primary}
              onClick={() => void onStartCheckInInSanctum("Let's do a quick Coach check-in on my active quests and focus.")}
            >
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
                      onClick={() => void handleOpportunityAction(opp.id, "plan")}
                    >
                      <span>Plan</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Ghost}
                      onClick={() => void handleOpportunityAction(opp.id, "cancel")}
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
