import { useCallback, useEffect, useState, type FormEvent } from "react";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  AttentionSourceKind,
  BadgeTone,
  ButtonVariant,
  CheckinFinishOutcome,
  FrameVariant,
  GoalDomain,
  GoalLevel,
  GuardianInboxActionKind,
  PixelIconName,
  type AttentionItem,
  type AttentionProjection,
  type CheckinClaim,
  type CoachMorningFocus,
  type CoachRhythmSnapshot,
  type GoalDashboardStats,
  type GoalNode,
  type GuardianOpportunity,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "../components/primitives";

export interface QuestLogViewProps {
  bridge: SeraphHostBridge;
  onStartCheckInInSanctum: (prompt: string, options?: { stayOnView?: boolean }) => Promise<boolean | void>;
  onOpenSanctum?: () => void;
  onDiscussInSanctum?: (prompt: string) => void;
  onUnreadCountChange?: (count: number) => void;
  highlightedInboxItemId?: string | null;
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

export function QuestLogView({
  bridge,
  onStartCheckInInSanctum,
  onOpenSanctum,
  onDiscussInSanctum,
  onUnreadCountChange,
  highlightedInboxItemId = null,
}: QuestLogViewProps) {
  const [goals, setGoals] = useState<GoalNode[]>([]);
  const [dashboard, setDashboard] = useState<GoalDashboardStats | null>(null);
  const [opportunities, setOpportunities] = useState<GuardianOpportunity[]>([]);
  const [attentionItems, setAttentionItems] = useState<AttentionItem[]>([]);
  const [inboxBusyId, setInboxBusyId] = useState<string | null>(null);
  const [rhythm, setRhythm] = useState<CoachRhythmSnapshot | null>(null);
  const [morningFocus, setMorningFocus] = useState<CoachMorningFocus | null>(null);
  const [newGoalTitle, setNewGoalTitle] = useState("");
  const [newGoalLevel, setNewGoalLevel] = useState<GoalLevel>(GoalLevel.Weekly);
  const [newGoalDomain, setNewGoalDomain] = useState<GoalDomain>(GoalDomain.Productivity);
  const [loading, setLoading] = useState(true);
  const [mobileScopeNote, setMobileScopeNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadQuestLog = useCallback(async (options?: { preserveError?: boolean }) => {
    setLoading(true);
    if (!options?.preserveError) {
      setError(null);
    }
    try {
      const mobilePaired = await isMobilePairingActive(bridge);
      if (mobilePaired) {
        setMobileScopeNote(
          "Full goal tree and guardian queue are available on desktop/web; Coach rhythm and check-ins are active on paired mobile.",
        );
        setAttentionItems([]);
        onUnreadCountChange?.(0);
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
        bridge.apiFetch("/api/guardian/inbox/attention?limit=20", { cache: "no-store" }),
      ]);
      const [treeRes, dashRes, oppRes, rhythmRes, focusRes, attentionRes] = results;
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
      if (attentionRes.status === "fulfilled" && attentionRes.value.ok) {
        const attn = (await attentionRes.value.json()) as Partial<AttentionProjection>;
        const items = Array.isArray(attn.items) ? attn.items : [];
        setAttentionItems(items);
        onUnreadCountChange?.(typeof attn.unread_count === "number" ? attn.unread_count : items.length);
      }
    } catch {
      setError("Failed to refresh Quest Log state.");
    } finally {
      setLoading(false);
    }
  }, [bridge, onUnreadCountChange]);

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

  const handleInboxAction = async (item: AttentionItem, action: GuardianInboxActionKind) => {
    setInboxBusyId(item.id);
    setError(null);
    const body: Record<string, unknown> = {
      action,
      expected_revision: item.revision,
      idempotency_key: makeIdempotencyKey(),
    };
    if (action === GuardianInboxActionKind.Snooze) {
      body.until = new Date(Date.now() + 3600 * 1000).toISOString();
    }
    try {
      const resp = await bridge.apiFetch(
        `/api/guardian/inbox/${encodeURIComponent(item.id)}/actions`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      if (!resp.ok) {
        setError(
          resp.status === 409
            ? "Inbox item changed — refreshed to latest revision."
            : `Could not apply inbox action (${resp.status}).`,
        );
        await loadQuestLog({ preserveError: true });
        return;
      }
      await loadQuestLog();
    } catch {
      setError("Could not apply inbox action due to network error.");
    } finally {
      setInboxBusyId(null);
    }
  };

  const handleStartCheckinItem = async (item: AttentionItem) => {
    setInboxBusyId(item.id);
    setError(null);
    try {
      const claimBody: Record<string, string> = {};
      if (item.kind) claimBody.kind = item.kind;
      if (item.day) claimBody.day = item.day;
      const claimResp = await bridge.apiFetch("/api/guardian/inbox/checkins/claim", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(claimBody),
      });
      if (!claimResp.ok) {
        setError(`Could not claim check-in (${claimResp.status}).`);
        return;
      }
      const data = (await claimResp.json()) as { claim?: CheckinClaim | null };
      if (!data.claim) {
        await loadQuestLog();
        return;
      }
      const claim = data.claim;
      let outcome = CheckinFinishOutcome.Sent;
      try {
        const accepted = await onStartCheckInInSanctum(
          `Let's do my ${claim.kind} Coach check-in for ${claim.day}.`,
          { stayOnView: true },
        );
        if (accepted === false) {
          outcome = CheckinFinishOutcome.NotStarted;
          setError("Could not start check-in in Sanctum — check-in restored.");
        }
      } catch {
        outcome = CheckinFinishOutcome.NotStarted;
        setError("Could not start check-in in Sanctum — check-in restored.");
      }
      const finishResp = await bridge.apiFetch("/api/guardian/inbox/checkins/finish", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: claim.kind,
          day: claim.day,
          receipt: claim.receipt,
          outcome,
        }),
      });
      const finishPayload = (await finishResp.json().catch(() => null)) as { settled?: boolean } | null;
      if (!finishResp.ok || finishPayload?.settled !== true) {
        setError("Check-in reservation could not be settled — refresh and retry.");
        await loadQuestLog({ preserveError: true });
        return;
      }
      if (outcome === CheckinFinishOutcome.Sent) {
        onOpenSanctum?.();
        return;
      }
      await loadQuestLog({ preserveError: outcome === CheckinFinishOutcome.NotStarted });
    } catch {
      setError("Could not settle check-in due to network error.");
    } finally {
      setInboxBusyId(null);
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
        {!mobileScopeNote ? (
          <PixelFrame className="px-card" data-testid="guardian-inbox-card">
            <div className="px-row-between">
              <h3 className="px-title">Proactive Inbox</h3>
              <PixelBadge tone={attentionItems.length > 0 ? BadgeTone.NeedsYou : BadgeTone.Off}>
                {attentionItems.length}
              </PixelBadge>
            </div>
            {attentionItems.length === 0 ? (
              <div className="px-muted">Inbox is clear.</div>
            ) : (
              <ul className="px-list">
                {attentionItems.map((item) => {
                  const isHighlighted = highlightedInboxItemId === item.id;
                  const discussPrompt = `Let's discuss "${item.title}": ${item.summary || item.state}`;
                  return (
                    <li
                      key={`${item.source_kind}:${item.id}`}
                      className="px-list-item"
                      aria-current={isHighlighted ? "true" : undefined}
                      style={isHighlighted ? { borderColor: "var(--px-gold)" } : undefined}
                    >
                      <div className="px-row-between">
                        <strong>{item.title}</strong>
                        <PixelBadge tone={BadgeTone.Working}>{item.source_kind}</PixelBadge>
                      </div>
                      {item.summary ? <div className="px-muted">{item.summary}</div> : null}
                      <div className="px-row-gap">
                        {item.source_kind === AttentionSourceKind.GuardianInbox ? (
                          <>
                            {item.available_actions.includes(GuardianInboxActionKind.AcceptFollowup) ? (
                              <PixelButton
                                variant={ButtonVariant.Primary}
                                disabled={inboxBusyId === item.id}
                                onClick={() => void handleInboxAction(item, GuardianInboxActionKind.AcceptFollowup)}
                              >
                                <span>Accept</span>
                              </PixelButton>
                            ) : null}
                            {item.available_actions.includes(GuardianInboxActionKind.Snooze) ? (
                              <PixelButton
                                variant={ButtonVariant.Secondary}
                                disabled={inboxBusyId === item.id}
                                onClick={() => void handleInboxAction(item, GuardianInboxActionKind.Snooze)}
                              >
                                <span>Snooze</span>
                              </PixelButton>
                            ) : null}
                            {item.available_actions.includes(GuardianInboxActionKind.Dismiss) ? (
                              <PixelButton
                                variant={ButtonVariant.Ghost}
                                disabled={inboxBusyId === item.id}
                                onClick={() => void handleInboxAction(item, GuardianInboxActionKind.Dismiss)}
                              >
                                <span>Dismiss</span>
                              </PixelButton>
                            ) : null}
                          </>
                        ) : null}
                        {item.source_kind === AttentionSourceKind.CoachCheckin ? (
                          <PixelButton
                            variant={ButtonVariant.Primary}
                            disabled={inboxBusyId === item.id}
                            onClick={() => void handleStartCheckinItem(item)}
                          >
                            <span>Start Check-In</span>
                          </PixelButton>
                        ) : null}
                        {item.source_kind !== AttentionSourceKind.CoachCheckin && onDiscussInSanctum ? (
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            onClick={() => onDiscussInSanctum(discussPrompt)}
                          >
                            <span>Discuss in Chat</span>
                          </PixelButton>
                        ) : null}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </PixelFrame>
        ) : null}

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
