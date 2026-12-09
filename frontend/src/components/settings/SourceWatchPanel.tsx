import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import {
  nextCronRun,
  SOURCE_WATCH_SOURCE_ID,
  SourceWatchForm,
  sourceWatchBlocked,
  sourceWatchRecordId,
  type SourceWatchFormGoal,
  type SourceWatchListState,
  type SourceWatchRecord,
} from "../cockpit/SourceWatchForm";
import type { GoalInfo } from "../../types";
import { AccountCard, cardButton, markLastSeen, useCardDetails, type CardState } from "./settingsLayout";

function flattenGoals(goals: GoalInfo[]): SourceWatchFormGoal[] {
  const result: SourceWatchFormGoal[] = [];
  const visit = (goal: GoalInfo) => {
    result.push({
      id: goal.id,
      title: goal.title,
      revision: goal.revision,
      proactive_enabled: goal.proactive_enabled,
      admission_budget: goal.admission_budget,
    });
    goal.children?.forEach(visit);
  };
  goals.forEach(visit);
  return result;
}


/**
 * What a watch watches, for the card line: a web address shows only its host
 * ("example.org"), so no URL sits above Details; a file path stays as it is.
 * The full target stays under Details.
 */
export function watchTargetLabel(target: string): string {
  if (!/^https?:\/\//i.test(target.trim())) return target;
  try {
    return new URL(target.trim()).host || "a web address";
  } catch {
    return "a web address";
  }
}

/** One watch on the card: its goal and when it runs next, in plain words. */
export function goalWatchLine(watch: SourceWatchRecord, goals: SourceWatchFormGoal[], now: Date): string {
  // Two watches on one goal differ by what they watch, so name the source too.
  const title = goals.find((item) => item.id === watch.goal_id)?.title ?? "A goal";
  const source = watch.sources?.length === 1 ? watch.sources[0].target : undefined;
  const target = source ? watchTargetLabel(source) : undefined;
  const goal = target ? `${title}, watching ${target}` : title;
  if (sourceWatchBlocked(watch)) return `${goal}: blocked.`;
  if (watch.schedule?.enabled === false) {
    return `${goal}: ${watch.schedule.configured_enabled === false ? "runs only when you start it" : "paused"}.`;
  }
  const timezone = watch.schedule?.timezone || "UTC";
  const next = watch.schedule?.cron ? nextCronRun(watch.schedule.cron, timezone, now) : null;
  if (!next) return `${goal}: no next run set.`;
  let when: string;
  try {
    when = new Intl.DateTimeFormat(undefined, { timeZone: timezone, dateStyle: "medium", timeStyle: "short" }).format(next);
  } catch {
    when = next.toISOString();
  }
  return `${goal}: next run ${when}.`;
}

type GoalWatchesCard = CardState<"checking" | "unreadable" | "no-goals" | "none" | "blocked" | "on"> & {
  /** The goal whose watch Review lands on; the form lists one goal's watches at a time. */
  goalId?: string;
};

export interface GoalWatchesRead {
  goals: SourceWatchFormGoal[];
  goalsLoaded: boolean;
  goalsFailed: boolean;
  watches: SourceWatchListState;
}

/** The Goal watches card (#1280 design §3), from the goal read and the form's watch read. */
export function goalWatchesCard({ goals, goalsLoaded, goalsFailed, watches }: GoalWatchesRead): GoalWatchesCard {
  if (!goalsLoaded) {
    return goalsFailed
      ? { kind: "unreadable", status: "Seraph can't read your goals.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking goal watches…", tone: "off" };
  }
  if (goals.length === 0 && !watches.loaded) {
    const card: GoalWatchesCard = { kind: "no-goals", status: "No goals to watch yet.", tone: "off", detail: "Add a goal first, then add a watch here." };
    return goalsFailed ? markLastSeen(card) : card;
  }
  if (!watches.loaded) {
    return watches.failed
      ? { kind: "unreadable", status: "Seraph can't read the goal watches.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking goal watches…", tone: "off" };
  }
  const card = watchListCard(watches.watches);
  return goalsFailed || watches.failed ? markLastSeen(card) : card;
}

function watchListCard(watches: SourceWatchRecord[]): GoalWatchesCard {
  if (watches.length === 0) {
    return { kind: "none", status: "No goal watches yet.", tone: "off", action: "New watch", reveal: SOURCE_WATCH_SOURCE_ID };
  }
  const blocked = watches.filter(sourceWatchBlocked);
  if (blocked.length > 0) {
    return {
      kind: "blocked",
      status: watches.length === 1
        ? "The goal watch is blocked."
        : `${blocked.length} of ${watches.length} goal watches ${blocked.length === 1 ? "is" : "are"} blocked.`,
      tone: "warn",
      detail: "The reason is under Details.",
      action: "Review",
      reveal: sourceWatchRecordId(blocked[0].id),
      goalId: blocked[0].goal_id,
    };
  }
  return {
    kind: "on",
    status: watches.length === 1 ? "1 goal watch." : `${watches.length} goal watches.`,
    tone: "good",
    action: "New watch",
    reveal: SOURCE_WATCH_SOURCE_ID,
  };
}

/** Goal watches (the old Guardian section): the list with next runs on top, the form under Details. */
export function SourceWatchPanel() {
  const details = useCardDetails();
  const [goals, setGoals] = useState<SourceWatchFormGoal[]>([]);
  const [goalsLoaded, setGoalsLoaded] = useState(false);
  const [goalsFailed, setGoalsFailed] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [watchState, setWatchState] = useState<SourceWatchListState>({ watches: [], loaded: false, failed: false });
  const [reloadSignal, setReloadSignal] = useState(0);
  // Cleared once the form has applied it, so a remounted form can't apply it again.
  const [selectGoal, setSelectGoal] = useState<{ goalId: string; signal: number } | null>(null);
  const selectSignal = useRef(0);
  const goalSelected = useCallback(() => setSelectGoal(null), []);
  // Next runs move on with the clock: work them out again each minute.
  const [minuteTick, setMinuteTick] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => setMinuteTick((value) => value + 1), 60_000);
    return () => window.clearInterval(id);
  }, []);

  const loadGoals = useCallback(async () => {
    try {
      const response = await apiFetch(`${API_URL}/api/goals/tree`);
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setStatus("Goal labels unavailable; refresh before configuring a watch.");
        setGoalsFailed(true);
        return;
      }
      const tree = Array.isArray(payload)
        ? payload as GoalInfo[]
        : payload && typeof payload === "object" && Array.isArray((payload as { goals?: unknown }).goals)
          ? (payload as { goals: GoalInfo[] }).goals
          : [];
      setGoals(flattenGoals(tree));
      setGoalsLoaded(true);
      setGoalsFailed(false);
      setStatus(null);
    } catch {
      setStatus("Goal labels unavailable; refresh before configuring a watch.");
      setGoalsFailed(true);
    }
  }, []);

  useEffect(() => {
    void loadGoals();
  }, [loadGoals]);

  const tryAgain = () => {
    void loadGoals();
    setReloadSignal((value) => value + 1);
  };

  const read: GoalWatchesRead = { goals, goalsLoaded, goalsFailed, watches: watchState };
  const card = goalWatchesCard(read);
  // Next runs are worked out when the list changes and once a minute, not on every render.
  const lines = useMemo(() => {
    const now = new Date();
    return watchState.watches.map((watch) => ({ id: watch.id, text: goalWatchLine(watch, goals, now) }));
    // minuteTick only says a minute has passed, so `now` is read again.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [watchState.watches, goals, minuteTick]);
  // Review on a blocked watch first selects its goal, so its record is listed under Details.
  const blockedGoalId = card.goalId;
  const beforeReveal = blockedGoalId
    ? () => {
      selectSignal.current += 1;
      setSelectGoal({ goalId: blockedGoalId, signal: selectSignal.current });
    }
    : undefined;
  const body = watchState.loaded && lines.length > 0 ? (
    <ul className="flex flex-col gap-0.5 px-1 text-[10px] text-retro-text/80" aria-label="Goal watches">
      {lines.map((line) => <li key={line.id}>{line.text}</li>)}
    </ul>
  ) : null;

  return (
    <AccountCard
      label="Goal watches"
      status={card.status}
      tone={card.tone}
      detail={card.detail}
      action={cardButton(card, details, tryAgain, { beforeReveal })}
      details={details}
      body={body}
    >
      <div className="px-1">
        <div className="text-[9px] text-retro-text/40 mb-2">
          Choose a loaded goal and bounded cadence. Existing 15-minute watches stay visible as legacy schedules; new watches use the operator timezone.
        </div>
        {status ? <div className="text-[9px] text-retro-highlight mb-1" role="status">{status}</div> : null}
        {goals.length > 0 ? (
          <SourceWatchForm goal={null} goalOptions={goals} onWatchesChange={setWatchState} reloadSignal={reloadSignal} selectGoal={selectGoal} onGoalSelected={goalSelected} />
        ) : (
          <div className="text-[9px] text-retro-text/30">No goal revisions are available for a source watch.</div>
        )}
        <button
          type="button"
          onClick={() => void loadGoals()}
          className="mt-1 text-[9px] text-retro-highlight hover:text-retro-text uppercase tracking-wider"
        >
          Refresh goal labels
        </button>
      </div>
    </AccountCard>
  );
}
