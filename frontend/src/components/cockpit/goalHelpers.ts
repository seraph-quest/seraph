// Goal selection and outcome-state helpers (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type { GoalInfo, GoalLoopReceipt } from "../../types";
import type { OutcomeCockpitState } from "./OutcomeCockpitPanel";
export function collectGoalTitles(goals: GoalInfo[], limit: number): string[] {
  const titles: string[] = [];

  const visit = (items: GoalInfo[]) => {
    for (const item of items) {
      if (titles.length >= limit) return;
      titles.push(item.title);
      if (item.children?.length) visit(item.children);
    }
  };

  visit(goals);
  return titles;
}

/** Select the most actionable goal from the server-owned tree for the cockpit. */
export function flattenGoalTree(goals: GoalInfo[]): GoalInfo[] {
  const candidates: GoalInfo[] = [];
  const visit = (items: GoalInfo[]) => {
    items.forEach((item) => {
      candidates.push(item);
      if (item.children?.length) visit(item.children);
    });
  };
  visit(goals);
  return candidates;
}

export const CURRENT_GOAL_STATUSES = new Set([
  "active",
  "in_progress",
  "in-progress",
  "running",
  "paused",
  "blocked",
  "awaiting_approval",
  "awaiting-approval",
]);

export function activeGoalCandidates(goals: GoalInfo[]): GoalInfo[] {
  return flattenGoalTree(goals).filter((goal) => CURRENT_GOAL_STATUSES.has(goal.status.trim().toLowerCase()));
}

/** Select a goal only when the server tree provides a unique actionable identity. */
export function findCurrentGoal(goals: GoalInfo[]): GoalInfo | null {
  const candidates = flattenGoalTree(goals);
  const activeStatuses = new Set([
    "active",
    "in_progress",
    "in-progress",
    "running",
    "paused",
    "blocked",
    "awaiting_approval",
    "awaiting-approval",
  ]);
  const terminalStatuses = new Set([
    "completed",
    "complete",
    "done",
    "retired",
    "archived",
    "cancelled",
    "canceled",
  ]);
  const rank = (goal: GoalInfo) => {
    const status = goal.status.trim().toLowerCase();
    if (activeStatuses.has(status)) return 0;
    if (terminalStatuses.has(status)) return 2;
    return 1;
  };
  const active = candidates.filter((goal) => rank(goal) === 0);
  if (active.length > 1) return null;
  if (active.length === 1) return active[0] ?? null;
  const nonterminal = candidates.filter((goal) => rank(goal) === 1);
  if (nonterminal.length !== 1) return null;
  return [...nonterminal]
    .sort((left, right) => (
      rank(left) - rank(right)
      || left.level.localeCompare(right.level)
      || left.sort_order - right.sort_order
    ))[0] ?? null;
}

export function outcomeStateForReceipt(
  receipt: GoalLoopReceipt | null,
  criterionReady: boolean,
  goalStatus?: string | null,
): OutcomeCockpitState {
  if (!receipt) {
    const status = goalStatus?.trim().toLowerCase();
    return status && ["completed", "complete", "done"].includes(status)
      ? "partial_metadata"
      : criterionReady ? "active" : "partial_metadata";
  }
  const execution = receipt.execution_status?.trim().toLowerCase() ?? "unknown";
  const verification = receipt.verification?.trim().toLowerCase() ?? "unknown";
  if (execution === "failed" || verification === "failed") return "failed";
  if (execution === "blocked") return "blocked";
  if (["awaiting_approval", "pending_approval", "approval_required"].includes(execution)) {
    return "awaiting_approval";
  }
  if (["succeeded", "success", "completed", "complete"].includes(execution)) {
    return verification === "passed" && criterionReady ? "recovered" : "partial_metadata";
  }
  return execution === "running" || execution === "pending" ? "active" : "partial_metadata";
}

