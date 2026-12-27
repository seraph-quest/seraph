import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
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
  ProactiveInboxFilter,
  StandingGoalExitGateKind,
  StandingGoalStatus,
  WorkBoardAction,
  WorkBoardStatus,
  type SettingsSection,
  type AttentionItem,
  type AttentionProjection,
  type CheckinClaim,
  type CoachMorningFocus,
  type CoachRhythmSnapshot,
  type GoalDashboardStats,
  type GoalNode,
  type GuardianOpportunity,
  type StandingGoalContract,
  type WorkBoardTaskSummary,
} from "../types";
import { TodayStrip } from "../components/TodayStrip";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon, PixelSelect, PixelTabs } from "../components/primitives";
import { RoutinesTab } from "../components/RoutinesTab";
import { WorkBoardNewTaskMenu } from "../components/WorkBoardNewTaskMenu";
import { WorkBoardTaskInspector } from "../components/WorkBoardTaskInspector";

export enum QuestLogTab {
  Quests = "quests",
  WorkBoard = "workboard",
  Routines = "routines",
}

enum StandingGoalAction {
  Evaluate = "evaluate",
  Pause = "pause",
  Resume = "resume",
  Cancel = "cancel",
}

const QUEST_LOG_TABS = [
  { id: QuestLogTab.Quests, label: "Quests & Inbox", icon: <PixelIcon name={PixelIconName.QuestLog} /> },
  { id: QuestLogTab.WorkBoard, label: "WorkBoard", icon: <PixelIcon name={PixelIconName.Check} /> },
  { id: QuestLogTab.Routines, label: "Routines", icon: <PixelIcon name={PixelIconName.Spark} /> },
];

const INBOX_FILTER_LABELS: Readonly<Record<ProactiveInboxFilter, string>> = {
  [ProactiveInboxFilter.All]: "All",
  [ProactiveInboxFilter.GuardianInbox]: "Inbox",
  [ProactiveInboxFilter.CoachCheckin]: "Check-Ins",
  [ProactiveInboxFilter.Other]: "Other",
};

function matchesInboxFilter(item: AttentionItem, filter: ProactiveInboxFilter): boolean {
  if (filter === ProactiveInboxFilter.All) return true;
  if (filter === ProactiveInboxFilter.GuardianInbox) {
    return item.source_kind === AttentionSourceKind.GuardianInbox;
  }
  if (filter === ProactiveInboxFilter.CoachCheckin) {
    return item.source_kind === AttentionSourceKind.CoachCheckin;
  }
  return (
    item.source_kind !== AttentionSourceKind.GuardianInbox
    && item.source_kind !== AttentionSourceKind.CoachCheckin
  );
}

function flattenGoals(nodes: GoalNode[]): GoalNode[] {
  const out: GoalNode[] = [];
  for (const node of nodes) {
    out.push(node);
    if (Array.isArray(node.children) && node.children.length > 0) {
      out.push(...flattenGoals(node.children));
    }
  }
  return out;
}

function workBoardStatusTone(status: string): BadgeTone {
  switch (status) {
    case WorkBoardStatus.Done:
      return BadgeTone.Ready;
    case WorkBoardStatus.Running:
    case WorkBoardStatus.Ready:
      return BadgeTone.Working;
    case WorkBoardStatus.Review:
      return BadgeTone.NeedsYou;
    case WorkBoardStatus.Blocked:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

function actionsForTaskStatus(status: string): Array<{ action: WorkBoardAction; label: string; variant: ButtonVariant }> {
  switch (status) {
    case WorkBoardStatus.Triage:
    case WorkBoardStatus.Todo:
      return [
        { action: WorkBoardAction.Promote, label: "Promote", variant: ButtonVariant.Primary },
        { action: WorkBoardAction.Cancel, label: "Cancel", variant: ButtonVariant.Ghost },
      ];
    case WorkBoardStatus.Ready:
      return [
        { action: WorkBoardAction.Pause, label: "Pause", variant: ButtonVariant.Secondary },
        { action: WorkBoardAction.Cancel, label: "Cancel", variant: ButtonVariant.Ghost },
      ];
    case WorkBoardStatus.Running:
      return [
        { action: WorkBoardAction.Pause, label: "Pause", variant: ButtonVariant.Secondary },
      ];
    case WorkBoardStatus.Blocked:
      return [
        { action: WorkBoardAction.Retry, label: "Retry", variant: ButtonVariant.Primary },
        { action: WorkBoardAction.Cancel, label: "Cancel", variant: ButtonVariant.Ghost },
      ];
    case WorkBoardStatus.Review:
      return [];
    case WorkBoardStatus.Done:
      return [{ action: WorkBoardAction.Archive, label: "Archive", variant: ButtonVariant.Ghost }];
    default:
      return [];
  }
}

function standingGoalStatusTone(status: string): BadgeTone {
  switch (status) {
    case StandingGoalStatus.Completed:
      return BadgeTone.Ready;
    case StandingGoalStatus.Active:
      return BadgeTone.Working;
    case StandingGoalStatus.Paused:
      return BadgeTone.NeedsYou;
    case StandingGoalStatus.Failed:
    case StandingGoalStatus.BudgetExhausted:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

export interface QuestLogViewProps {
  bridge: SeraphHostBridge;
  onStartCheckInInSanctum: (prompt: string, options?: { stayOnView?: boolean }) => Promise<boolean | void>;
  onOpenSanctum?: () => void;
  onDiscussInSanctum?: (prompt: string) => void;
  onOpenConnectors?: (focusTarget?: string) => void;
  onOpenSettings?: (section: SettingsSection, focusTarget?: string) => void;
  onUnreadCountChange?: (count: number) => void;
  highlightedInboxItemId?: string | null;
  requestedSubTab?: { tab: QuestLogTab; token: number; focusTarget?: string | null } | null;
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
  onOpenConnectors,
  onOpenSettings,
  onUnreadCountChange,
  highlightedInboxItemId = null,
  requestedSubTab = null,
}: QuestLogViewProps) {
  const [goals, setGoals] = useState<GoalNode[]>([]);
  const [dashboard, setDashboard] = useState<GoalDashboardStats | null>(null);
  const [opportunities, setOpportunities] = useState<GuardianOpportunity[]>([]);
  const [attentionItems, setAttentionItems] = useState<AttentionItem[]>([]);
  const [inboxFilter, setInboxFilter] = useState<ProactiveInboxFilter>(ProactiveInboxFilter.All);
  const [inboxNotice, setInboxNotice] = useState<string | null>(null);
  const [inboxBusyId, setInboxBusyId] = useState<string | null>(null);
  const [rhythm, setRhythm] = useState<CoachRhythmSnapshot | null>(null);
  const [morningFocus, setMorningFocus] = useState<CoachMorningFocus | null>(null);
  const [newGoalTitle, setNewGoalTitle] = useState("");
  const [newGoalLevel, setNewGoalLevel] = useState<GoalLevel>(GoalLevel.Weekly);
  const [newGoalDomain, setNewGoalDomain] = useState<GoalDomain>(GoalDomain.Productivity);
  const [loading, setLoading] = useState(true);
  const [mobileScopeNote, setMobileScopeNote] = useState<string | null>(null);
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(() =>
    bridge.getMobilePairingStatus ? null : false,
  );
  const [error, setError] = useState<string | null>(null);
  const [standingGoals, setStandingGoals] = useState<StandingGoalContract[]>([]);
  const [standingGoalNotice, setStandingGoalNotice] = useState<string | null>(null);
  const [standingGoalBusyId, setStandingGoalBusyId] = useState<string | null>(null);
  const [sgFormOpen, setSgFormOpen] = useState(false);
  const [sgGoalId, setSgGoalId] = useState("");
  const [sgTitle, setSgTitle] = useState("");
  const [sgGateKind, setSgGateKind] = useState<StandingGoalExitGateKind>(StandingGoalExitGateKind.FileExists);
  const [sgGatePath, setSgGatePath] = useState("");
  const [sgGatePattern, setSgGatePattern] = useState("");
  const [sgMaxIterations, setSgMaxIterations] = useState("10");

  const loadQuestLog = useCallback(async (options?: { preserveError?: boolean }) => {
    setLoading(true);
    if (!options?.preserveError) {
      setError(null);
    }
    try {
      const mobilePaired = await isMobilePairingActive(bridge);
      setMobileLocked(mobilePaired);
      if (mobilePaired) {
        setMobileScopeNote(
          "Full goal tree and guardian queue are available on desktop/web; Coach rhythm and check-ins are active on paired mobile.",
        );
        setAttentionItems([]);
        setStandingGoals([]);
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
        bridge.apiFetch("/api/work-board/standing-goals", { cache: "no-store" }),
      ]);
      const [treeRes, dashRes, oppRes, rhythmRes, focusRes, attentionRes, standingRes] = results;
      if (results.every((r) => r.status === "rejected" || !r.value.ok)) {
        const authFailed = results.some(
          (r) => r.status === "fulfilled" && (r.value.status === 401 || r.value.status === 403),
        );
        setError(
          authFailed
            ? "Operator sign-in required to load Tasks & Goals."
            : "Failed to refresh Tasks & Goals state.",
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
      if (standingRes.status === "fulfilled" && standingRes.value.ok) {
        const sgData = (await standingRes.value.json()) as { contracts?: unknown };
        setStandingGoals(Array.isArray(sgData.contracts) ? (sgData.contracts as StandingGoalContract[]) : []);
      } else {
        const status = standingRes.status === "fulfilled" ? standingRes.value.status : null;
        setStandingGoalNotice(
          status !== null
            ? `Could not load standing goals (HTTP ${status}).`
            : "Network error while loading standing goals.",
        );
      }
    } catch {
      setError("Failed to refresh Tasks & Goals state.");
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
      setError("Opportunity revision unavailable; refresh Tasks & Goals and try again.");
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
          setError("Could not start check-in in Chat — check-in restored.");
        }
      } catch {
        outcome = CheckinFinishOutcome.NotStarted;
        setError("Could not start check-in in Chat — check-in restored.");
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

  const activeGoalsList = flattenGoals(goals).filter((g) => g.status === "active");

  const handleCreateStandingGoal = async (event: FormEvent) => {
    event.preventDefault();
    const targetGoalId = sgGoalId || activeGoalsList[0]?.id || "";
    const title = sgTitle.trim();
    const relativePath = sgGatePath.trim();
    const pattern = sgGatePattern.trim();
    const maxIter = Number.parseInt(sgMaxIterations, 10);
    if (!targetGoalId || !title || !relativePath) {
      setStandingGoalNotice("Select an active goal, title, and workspace-relative path.");
      return;
    }
    if (sgGateKind === StandingGoalExitGateKind.FileContains && !pattern) {
      setStandingGoalNotice("Pattern is required for file_contains exit gates.");
      return;
    }
    if (!Number.isFinite(maxIter) || maxIter < 1 || maxIter > 50) {
      setStandingGoalNotice("Max iterations must be between 1 and 50.");
      return;
    }
    setStandingGoalBusyId("create");
    setStandingGoalNotice(null);
    try {
      const gate = sgGateKind === StandingGoalExitGateKind.FileContains
        ? { gate_id: "gate-1", kind: StandingGoalExitGateKind.FileContains, relative_path: relativePath, pattern }
        : { gate_id: "gate-1", kind: StandingGoalExitGateKind.FileExists, relative_path: relativePath };
      const resp = await bridge.apiFetch("/api/work-board/standing-goals", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          goal_id: targetGoalId,
          title,
          exit_gates: [gate],
          max_iterations: maxIter,
        }),
      });
      if (!resp.ok) {
        setStandingGoalNotice(`Could not create standing goal (${resp.status}).`);
        return;
      }
      setSgTitle("");
      setSgGatePath("");
      setSgGatePattern("");
      setSgFormOpen(false);
      setStandingGoalNotice("Standing goal created.");
      await loadQuestLog({ preserveError: true });
    } catch {
      setStandingGoalNotice("Network error while creating standing goal.");
    } finally {
      setStandingGoalBusyId(null);
    }
  };

  const handleStandingGoalAction = async (
    contractId: string,
    action: StandingGoalAction,
  ) => {
    setStandingGoalBusyId(`${contractId}:${action}`);
    setStandingGoalNotice(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/work-board/standing-goals/${encodeURIComponent(contractId)}/${action}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(action === StandingGoalAction.Evaluate ? { note: "operator_ui" } : { reason: "operator_ui" }),
        },
      );
      if (!resp.ok) {
        setStandingGoalNotice(`Standing goal ${action} failed (${resp.status}).`);
        return;
      }
      setStandingGoalNotice(`Standing goal ${action} completed.`);
      await loadQuestLog({ preserveError: true });
    } catch {
      setStandingGoalNotice(`Network error during standing goal ${action}.`);
    } finally {
      setStandingGoalBusyId(null);
    }
  };

  const handleCheckIn = async () => {
    setError(null);
    try {
      await onStartCheckInInSanctum("Let's do a quick Coach check-in on my active quests and focus.");
    } catch {
      setError("Could not start check-in in Chat.");
    }
  };

  const [activeTab, setActiveTab] = useState<QuestLogTab>(requestedSubTab?.tab ?? QuestLogTab.Quests);
  const lastRequestedTabTokenRef = useRef<number | null>(requestedSubTab?.token ?? null);
  useEffect(() => {
    if (!requestedSubTab) return;
    if (lastRequestedTabTokenRef.current === requestedSubTab.token) return;
    lastRequestedTabTokenRef.current = requestedSubTab.token;
    setActiveTab(requestedSubTab.tab);
  }, [requestedSubTab]);
  const [workTasks, setWorkTasks] = useState<WorkBoardTaskSummary[]>([]);
  const [workStatusFilter, setWorkStatusFilter] = useState<string>("");
  const [workLoading, setWorkLoading] = useState(false);
  const [workError, setWorkError] = useState<string | null>(null);
  const [newTaskTitle, setNewTaskTitle] = useState("");
  const [newTaskBody, setNewTaskBody] = useState("");
  const [newTaskGoalId, setNewTaskGoalId] = useState("");
  const [workBusyId, setWorkBusyId] = useState<string | null>(null);
  const [showNewTaskMenu, setShowNewTaskMenu] = useState(false);
  const [inspectedTaskId, setInspectedTaskId] = useState<string | null>(null);
  const [workMobileLocked, setWorkMobileLocked] = useState(false);

  const loadWorkBoard = useCallback(async () => {
    setWorkLoading(true);
    setWorkError(null);
    try {
      const mobilePaired = await isMobilePairingActive(bridge);
      setWorkMobileLocked(mobilePaired);
      if (mobilePaired) {
        setWorkTasks([]);
        setShowNewTaskMenu(false);
        setInspectedTaskId(null);
        return;
      }
      const query = workStatusFilter
        ? `?limit=50&status=${encodeURIComponent(workStatusFilter)}`
        : "?limit=50";
      const resp = await bridge.apiFetch(`/api/work-board/tasks${query}`, { cache: "no-store" });
      if (!resp.ok) {
        setWorkError(
          resp.status === 401 || resp.status === 403
            ? "Operator sign-in required to load WorkBoard."
            : `Failed to load WorkBoard tasks (HTTP ${resp.status}).`,
        );
        return;
      }
      const data = (await resp.json()) as { tasks?: WorkBoardTaskSummary[] };
      setWorkTasks(Array.isArray(data.tasks) ? data.tasks : []);
    } catch {
      setWorkError("Failed to load WorkBoard tasks due to a network error.");
    } finally {
      setWorkLoading(false);
    }
  }, [bridge, workStatusFilter]);

  useEffect(() => {
    if (activeTab === QuestLogTab.WorkBoard) {
      void loadWorkBoard();
    }
  }, [activeTab, loadWorkBoard]);

  const flatGoals = flattenGoals(goals);
  const selectedGoal = flatGoals.find((g) => g.id === newTaskGoalId) ?? flatGoals[0] ?? null;

  const handleCreateWorkTask = async (event: FormEvent) => {
    event.preventDefault();
    const title = newTaskTitle.trim();
    if (!title || !selectedGoal) return;
    setWorkBusyId("create");
    setWorkError(null);
    try {
      const resp = await bridge.apiFetch("/api/work-board/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title,
          body: newTaskBody.trim(),
          goal_id: selectedGoal.id,
          goal_revision: selectedGoal.revision ?? 1,
          idempotency_key: makeIdempotencyKey(),
        }),
      });
      if (!resp.ok) {
        setWorkError(`Failed to create durable task (HTTP ${resp.status}).`);
        return;
      }
      setNewTaskTitle("");
      setNewTaskBody("");
      await loadWorkBoard();
    } catch {
      setWorkError("Failed to create durable task due to a network error.");
    } finally {
      setWorkBusyId(null);
    }
  };

  const handleWorkTaskAction = async (task: WorkBoardTaskSummary, action: WorkBoardAction) => {
    setWorkBusyId(task.task_id);
    setWorkError(null);
    try {
      const resp = await bridge.apiFetch(`/api/work-board/tasks/${encodeURIComponent(task.task_id)}/actions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action,
          expected_revision: task.task_revision,
        }),
      });
      if (!resp.ok) {
        setWorkError(`Task action '${action}' failed (HTTP ${resp.status}).`);
        return;
      }
      await loadWorkBoard();
    } catch {
      setWorkError(`Task action '${action}' failed due to a network error.`);
    } finally {
      setWorkBusyId(null);
    }
  };

  const handlePromoteInboxItem = async (item: AttentionItem) => {
    const activeGoal =
      flatGoals.find((g) => g.id === newTaskGoalId && g.status === "active")
      ?? flatGoals.find((g) => g.status === "active")
      ?? null;
    if (!activeGoal) {
      setError("Create an active Quest first to promote inbox items to WorkBoard.");
      return;
    }
    const busyKey = `${item.source_kind}:${item.id}`;
    setInboxBusyId(busyKey);
    setInboxNotice(null);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/work-board/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: item.title.slice(0, 200),
          body: (item.summary || item.state || "").slice(0, 4000),
          goal_id: activeGoal.id,
          goal_revision: activeGoal.revision ?? 1,
          idempotency_key: `promote:${item.source_kind}:${item.id}:r${item.revision}`.slice(0, 256),
        }),
      });
      if (!resp.ok) {
        if (resp.status === 409) {
          setError("Quest or inbox item changed — refreshed to latest revision.");
          await loadQuestLog({ preserveError: true });
        } else {
          setError(`Could not promote inbox item to WorkBoard (${resp.status}).`);
        }
        return;
      }
      setInboxNotice(`Promoted "${item.title}" to WorkBoard.`);
    } catch {
      setError("Could not promote inbox item to WorkBoard due to network error.");
    } finally {
      setInboxBusyId(null);
    }
  };

  const filteredAttentionItems = attentionItems.filter((item) => matchesInboxFilter(item, inboxFilter));

  const activeWorkCount = workTasks.filter((task) => {
    const status = String(task.status).toLowerCase();
    return status !== WorkBoardStatus.Done && status !== "cancelled" && status !== WorkBoardStatus.Archived;
  }).length;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "12px" }} data-testid="quest-log-view">
      {mobileLocked === false ? (
        <TodayStrip
          bridge={bridge}
          mobileLocked={mobileLocked}
          activeWorkCount={activeWorkCount}
          onDiscussInSanctum={onDiscussInSanctum}
          onOpenConnectors={onOpenConnectors}
        />
      ) : null}
      <div className="px-row-between">
        <PixelTabs
          tabs={QUEST_LOG_TABS}
          active={activeTab}
          onSelect={setActiveTab}
          ariaLabel="Tasks & Goals Sections"
        />
      </div>
      {activeTab === QuestLogTab.Routines ? (
        mobileScopeNote || mobileLocked === true ? (
          <PixelFrame className="px-card" data-testid="routines-mobile-scope-note">
            <div className="px-muted">
              Routines, source watches, and governed schedules are managed from desktop or web while mobile pairing is active.
            </div>
          </PixelFrame>
        ) : mobileLocked === false ? (
          <RoutinesTab bridge={bridge} onOpenSettings={onOpenSettings} />
        ) : null
      ) : activeTab === QuestLogTab.WorkBoard ? (
        <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="workboard-view">
          <div className="px-row-between">
            <h2 className="px-title">Durable WorkBoard</h2>
            <div className="px-row-gap">
              <PixelSelect
                compact
                aria-label="Filter WorkBoard Status"
                value={workStatusFilter}
                onChange={(e) => setWorkStatusFilter(e.target.value)}
              >
                <option value="">All</option>
                {(Object.values(WorkBoardStatus) as WorkBoardStatus[]).map((status) => (
                  <option key={status} value={status}>
                    {status}
                  </option>
                ))}
              </PixelSelect>
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={Boolean(mobileScopeNote) || workMobileLocked}
                onClick={() => setShowNewTaskMenu((v) => !v)}
              >
                <PixelIcon name={PixelIconName.Plus} />
                <span>{showNewTaskMenu ? "Hide Typed Menu" : "New Typed Task"}</span>
              </PixelButton>
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadWorkBoard()}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            </div>
          </div>
          {mobileScopeNote ? (
            <div className="px-muted" data-testid="workboard-mobile-scope-note">
              Durable WorkBoard tasks are available on desktop/web; Coach rhythm and check-ins remain active on paired mobile.
            </div>
          ) : (
            <>
              {workError ? <div className="px-muted">{workError}</div> : null}
              {showNewTaskMenu && !workMobileLocked ? (
                <WorkBoardNewTaskMenu
                  bridge={bridge}
                  goals={flatGoals}
                  onCreated={loadWorkBoard}
                  onClose={() => setShowNewTaskMenu(false)}
                />
              ) : null}
              {inspectedTaskId && !workMobileLocked ? (
                <WorkBoardTaskInspector
                  bridge={bridge}
                  taskId={inspectedTaskId}
                  onUpdated={loadWorkBoard}
                  onClose={() => setInspectedTaskId(null)}
                />
              ) : null}
              <form onSubmit={(e) => void handleCreateWorkTask(e)} className="px-editor-card">
                <div className="px-editor-grid">
                  <label className="px-form-row">
                    <span className="px-label">Goal</span>
                    <select
                      className="px-select"
                      aria-label="WorkBoard Goal"
                      value={selectedGoal?.id ?? ""}
                      onChange={(e) => setNewTaskGoalId(e.target.value)}
                      disabled={flatGoals.length === 0}
                    >
                      {flatGoals.length === 0 ? (
                        <option value="">No goals available</option>
                      ) : (
                        flatGoals.map((goal) => (
                          <option key={goal.id} value={goal.id}>
                            {goal.title}
                          </option>
                        ))
                      )}
                    </select>
                  </label>
                  <label className="px-form-row">
                    <span className="px-label">Task Title</span>
                    <input
                      className="px-input"
                      aria-label="WorkBoard Task Title"
                      placeholder="New durable task..."
                      value={newTaskTitle}
                      onChange={(e) => setNewTaskTitle(e.target.value)}
                    />
                  </label>
                </div>
                <label className="px-form-row">
                  <span className="px-label">Details (optional)</span>
                  <input
                    className="px-input"
                    aria-label="WorkBoard Task Body"
                    placeholder="Context or acceptance note..."
                    value={newTaskBody}
                    onChange={(e) => setNewTaskBody(e.target.value)}
                  />
                </label>
                {flatGoals.length === 0 ? (
                  <div className="px-muted">Create a goal first to add a durable task.</div>
                ) : null}
                <div className="px-row-gap">
                  <PixelButton
                    type="submit"
                    variant={ButtonVariant.Primary}
                    disabled={!selectedGoal || !newTaskTitle.trim() || workBusyId === "create"}
                  >
                    <PixelIcon name={PixelIconName.Plus} />
                    <span>Add Task</span>
                  </PixelButton>
                </div>
              </form>
              {workLoading && workTasks.length === 0 ? (
                <div className="px-muted">Loading WorkBoard tasks...</div>
              ) : workTasks.length === 0 ? (
                <div className="px-muted">No durable tasks found.</div>
              ) : (
                <ul className="px-list">
                  {workTasks.map((task) => {
                    const actions = task.recovered_read_only ? [] : actionsForTaskStatus(String(task.status));
                    return (
                      <li key={task.task_id} className="px-list-item">
                        <div className="px-row-between">
                          <strong>{task.title}</strong>
                          <div className="px-row-gap">
                            <PixelBadge tone={workBoardStatusTone(String(task.status))}>
                              {String(task.status)}
                            </PixelBadge>
                            <PixelBadge tone={BadgeTone.Off}>rev {task.task_revision}</PixelBadge>
                            {task.recovered_read_only ? (
                              <PixelBadge tone={BadgeTone.NeedsYou}>Read-only</PixelBadge>
                            ) : null}
                          </div>
                        </div>
                        {task.body ? <div className="px-muted">{task.body}</div> : null}
                        <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            onClick={() => setInspectedTaskId(task.task_id)}
                          >
                            <span>Inspect</span>
                          </PixelButton>
                          {actions.map((item) => (
                            <PixelButton
                              key={item.action}
                              variant={item.variant}
                              disabled={workBusyId === task.task_id}
                              onClick={() => void handleWorkTaskAction(task, item.action)}
                            >
                              <span>{item.label}</span>
                            </PixelButton>
                          ))}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          )}
        </PixelFrame>
      ) : (
    <div className="px-panel-grid">
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h2 className="px-title">Tasks & Goals</h2>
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
            {inboxNotice ? (
              <div className="px-muted" data-testid="inbox-notice">{inboxNotice}</div>
            ) : null}
            {attentionItems.length > 0 ? (
              <div className="px-row-gap" data-testid="inbox-filter-pills">
                {(Object.values(ProactiveInboxFilter) as ProactiveInboxFilter[]).map((filter) => {
                  const count = attentionItems.filter((entry) => matchesInboxFilter(entry, filter)).length;
                  return (
                    <PixelButton
                      key={filter}
                      variant={inboxFilter === filter ? ButtonVariant.Primary : ButtonVariant.Ghost}
                      aria-pressed={inboxFilter === filter}
                      onClick={() => setInboxFilter(filter)}
                    >
                      <span>{INBOX_FILTER_LABELS[filter]} ({count})</span>
                    </PixelButton>
                  );
                })}
              </div>
            ) : null}
            {filteredAttentionItems.length === 0 ? (
              <div className="px-muted">
                {attentionItems.length === 0 ? "Inbox is clear." : "No inbox items match this filter."}
              </div>
            ) : (
              <ul className="px-list">
                {filteredAttentionItems.map((item) => {
                  const isHighlighted = highlightedInboxItemId === item.id;
                  const discussPrompt = `Let's discuss "${item.title}": ${item.summary || item.state}`;
                  const draftReplyPrompt = `Draft a concise reply for "${item.title}": ${item.summary || item.state}. Do not send anything until I review and approve.`;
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
                        {item.source_kind !== AttentionSourceKind.CoachCheckin ? (
                          <PixelButton
                            variant={ButtonVariant.Secondary}
                            disabled={inboxBusyId === `${item.source_kind}:${item.id}` || inboxBusyId === item.id}
                            onClick={() => void handlePromoteInboxItem(item)}
                          >
                            <span>Promote to WorkBoard</span>
                          </PixelButton>
                        ) : null}
                        {item.source_kind === AttentionSourceKind.GuardianInbox && onDiscussInSanctum ? (
                          <PixelButton
                            variant={ButtonVariant.Secondary}
                            onClick={() => onDiscussInSanctum(draftReplyPrompt)}
                          >
                            <span>Draft Reply</span>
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

        {mobileLocked === false ? (
          <PixelFrame className="px-card" data-testid="standing-goals-card">
            <div className="px-row-between">
              <h3 className="px-title">Standing Goals</h3>
              <div className="px-row-gap">
                <PixelBadge
                  tone={
                    standingGoals.some((c) => c.status === StandingGoalStatus.Active)
                      ? BadgeTone.Working
                      : BadgeTone.Off
                  }
                >
                  {standingGoals.filter((c) => c.status === StandingGoalStatus.Active).length} active
                </PixelBadge>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => setSgFormOpen((open) => !open)}
                >
                  <PixelIcon name={PixelIconName.Plus} />
                  <span>{sgFormOpen ? "Close" : "New Contract"}</span>
                </PixelButton>
              </div>
            </div>
            {standingGoalNotice ? (
              <div className="px-muted" data-testid="standing-goal-notice">{standingGoalNotice}</div>
            ) : null}
            {sgFormOpen ? (
              <form
                onSubmit={(e) => void handleCreateStandingGoal(e)}
                style={{ display: "flex", flexDirection: "column", gap: "6px" }}
              >
                <select
                  className="px-select"
                  aria-label="Standing Goal Parent"
                  value={sgGoalId || activeGoalsList[0]?.id || ""}
                  onChange={(e) => setSgGoalId(e.target.value)}
                >
                  {activeGoalsList.length === 0 ? (
                    <option value="">No active goals</option>
                  ) : (
                    activeGoalsList.map((goal) => (
                      <option key={goal.id} value={goal.id}>
                        {goal.title}
                      </option>
                    ))
                  )}
                </select>
                <input
                  type="text"
                  className="px-input"
                  aria-label="Standing Goal Title"
                  placeholder="Standing goal contract title..."
                  value={sgTitle}
                  onChange={(e) => setSgTitle(e.target.value)}
                />
                <div className="px-row-gap">
                  <select
                    className="px-select"
                    aria-label="Exit Gate Kind"
                    value={sgGateKind}
                    onChange={(e) => setSgGateKind(e.target.value as StandingGoalExitGateKind)}
                  >
                    <option value={StandingGoalExitGateKind.FileExists}>File exists</option>
                    <option value={StandingGoalExitGateKind.FileContains}>File contains</option>
                  </select>
                  <input
                    type="number"
                    className="px-input"
                    aria-label="Max Iterations"
                    min={1}
                    max={50}
                    style={{ maxWidth: "76px" }}
                    value={sgMaxIterations}
                    onChange={(e) => setSgMaxIterations(e.target.value)}
                  />
                </div>
                <input
                  type="text"
                  className="px-input"
                  aria-label="Exit Gate Path"
                  placeholder="Workspace-relative path (e.g. docs/done.md)"
                  value={sgGatePath}
                  onChange={(e) => setSgGatePath(e.target.value)}
                />
                {sgGateKind === StandingGoalExitGateKind.FileContains ? (
                  <input
                    type="text"
                    className="px-input"
                    aria-label="Exit Gate Pattern"
                    placeholder="Required substring..."
                    value={sgGatePattern}
                    onChange={(e) => setSgGatePattern(e.target.value)}
                  />
                ) : null}
                <PixelButton
                  type="submit"
                  variant={ButtonVariant.Secondary}
                  disabled={standingGoalBusyId !== null || activeGoalsList.length === 0}
                >
                  <PixelIcon name={PixelIconName.Plus} />
                  <span>Add Standing Goal</span>
                </PixelButton>
              </form>
            ) : null}
            {standingGoals.length === 0 ? (
              <div className="px-muted">No standing goal contracts yet.</div>
            ) : (
              <ul className="px-list">
                {standingGoals.map((contract) => {
                  const lastCheckpoint = contract.checkpoints && contract.checkpoints.length > 0
                    ? contract.checkpoints[contract.checkpoints.length - 1]
                    : null;
                  const isActive = contract.status === StandingGoalStatus.Active;
                  const isPaused = contract.status === StandingGoalStatus.Paused;
                  return (
                    <li key={contract.contract_id} className="px-list-item">
                      <div className="px-row-between">
                        <strong>{contract.title}</strong>
                        <PixelBadge tone={standingGoalStatusTone(contract.status)}>
                          {contract.status}
                        </PixelBadge>
                      </div>
                      <div className="px-muted">
                        Iterations: {contract.iteration_count}/{contract.max_iterations} · Gates: {contract.exit_gates.length}
                        {lastCheckpoint ? ` · Last: ${lastCheckpoint.all_gates_passed ? "passed" : "pending"}` : ""}
                      </div>
                      {isActive || isPaused ? (
                        <div className="px-row-gap">
                          {isActive ? (
                            <>
                              <PixelButton
                                variant={ButtonVariant.Primary}
                                disabled={standingGoalBusyId !== null}
                                onClick={() => void handleStandingGoalAction(contract.contract_id, StandingGoalAction.Evaluate)}
                              >
                                <span>Evaluate</span>
                              </PixelButton>
                              <PixelButton
                                variant={ButtonVariant.Secondary}
                                disabled={standingGoalBusyId !== null}
                                onClick={() => void handleStandingGoalAction(contract.contract_id, StandingGoalAction.Pause)}
                              >
                                <span>Pause</span>
                              </PixelButton>
                            </>
                          ) : null}
                          {isPaused ? (
                            <PixelButton
                              variant={ButtonVariant.Primary}
                              disabled={standingGoalBusyId !== null}
                              onClick={() => void handleStandingGoalAction(contract.contract_id, StandingGoalAction.Resume)}
                            >
                              <span>Resume</span>
                            </PixelButton>
                          ) : null}
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={standingGoalBusyId !== null}
                            onClick={() => void handleStandingGoalAction(contract.contract_id, StandingGoalAction.Cancel)}
                          >
                            <span>Cancel</span>
                          </PixelButton>
                        </div>
                      ) : null}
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
            Check-ins happen directly inside the single Chat thread — no separate Coach chat window.
          </div>
          {rhythm ? (
            <div className="px-row-gap">
              <PixelBadge
                tone={
                  rhythm.rules?.morning?.per === "off"
                    ? BadgeTone.Off
                    : rhythm.started
                      ? BadgeTone.Ready
                      : BadgeTone.Working
                }
              >
                {rhythm.rules?.morning?.per === "off"
                  ? "Morning Off"
                  : rhythm.started
                    ? `Rhythm since ${rhythm.started}`
                    : "Rhythm Ready"}
              </PixelBadge>
              {Array.isArray(rhythm.rest_days) && rhythm.rest_days.length > 0 ? (
                <PixelBadge tone={BadgeTone.Off}>
                  {rhythm.rest_days.length} rest day{rhythm.rest_days.length === 1 ? "" : "s"}
                </PixelBadge>
              ) : null}
            </div>
          ) : null}
          {morningFocus?.title ? (
            <div className="px-list-item">
              <span className="px-label">Morning Focus ({morningFocus.kind})</span>
              <div>{morningFocus.title}</div>
            </div>
          ) : null}
          <div className="px-row-gap">
            <PixelButton variant={ButtonVariant.Primary} onClick={() => void handleCheckIn()}>
              <PixelIcon name={PixelIconName.Spark} />
              <span>Start Check-In in Chat</span>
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
      )}
    </div>
  );
}
