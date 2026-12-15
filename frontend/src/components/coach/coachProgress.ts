import type { CoachActivity, CoachExerciseDoneRequest, CoachRecordView, CoachRhythm } from "../../lib/coachContracts";

export const COACH_EXERCISES = [
  ["morning", "Morning check-in", "Rehearse a principle before the day tests it.", "Principles"],
  ["evening", "Evening check-in", "Catch what stung and what went well.", "Principles"],
  ["reflect", "Reflect on a pain", "Look for the habit or setup behind a painful moment.", "Principles"],
  ["review", "Check a decision", "Compare what you predicted with what happened.", "Principles"],
  ["weekly", "Weekly review", "Find one pattern from the week worth turning into a rule.", "Principles"],
  ["capture", "Log a pain", "Capture a painful moment while it is fresh.", "Principles"],
  ["decide", "Make a decision", "Write down the alternatives and a prediction you can check.", "Principles"],
  ["principle", "Write a principle", "Turn a lesson into an if-then rule.", "Principles"],
  ["diagnose", "Diagnose a recurring problem", "Look for the root cause and design a fix.", "Principles"],
  ["quiet_room", "Quiet room", "Take a few minutes to reset in a calm place.", "Psycho-Cybernetics"],
  ["rehearse", "Rehearse", "Picture yourself handling a difficult moment as you intend.", "Psycho-Cybernetics"],
  ["acted_as", "Act as your self-image", "Notice when you act like the person you are becoming.", "Psycho-Cybernetics"],
  ["win", "Log a win", "Save a memory of what went well.", "Psycho-Cybernetics"],
  ["dry_run", "Dry run", "Walk through a coming challenge before it happens.", "Psycho-Cybernetics"],
  ["self_image", "Write a self-image", "Describe the person you are becoming in your own words.", "Psycho-Cybernetics"],
  ["pause", "Practice pausing", "Pause before reacting to a familiar trigger.", "Psycho-Cybernetics"],
  ["forgive", "Let an old hurt go", "Give a past hurt less room to steer you.", "Psycho-Cybernetics"],
  ["happiness", "One good thing on purpose", "Choose something to enjoy or appreciate today.", "Psycho-Cybernetics"],
] as const;

/** An exercise the operator can mark done by hand: the generated contract's ManualExerciseInput values. */
export type CoachManualExercise = CoachExerciseDoneRequest["exercise"];

// Keyed by the contract's union, so tsc fails when the backend adds or drops a manual exercise.
const MANUAL_EXERCISE_KEYS: Record<CoachManualExercise, true> = {
  quiet_room: true, acted_as: true, dry_run: true, pause: true, forgive: true, happiness: true,
};

export const MANUAL_EXERCISES: ReadonlySet<string> = new Set(Object.keys(MANUAL_EXERCISE_KEYS));

export function isManualExercise(id: string): id is CoachManualExercise {
  return MANUAL_EXERCISES.has(id);
}

function dateParts(now: number, timeZone?: string) {
  const format = (zone?: string) => new Intl.DateTimeFormat("en", {
    timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23",
  }).formatToParts(now);
  try {
    return format(timeZone);
  } catch {
    return format("UTC");
  }
}

export function calendarDay(now: number, timeZone?: string): string {
  const parts = dateParts(now, timeZone);
  return ["year", "month", "day"].map((kind) => parts.find((part) => part.type === kind)?.value).join("-");
}

function calendarHour(now: number, timeZone?: string): number {
  return Number(dateParts(now, timeZone).find((part) => part.type === "hour")?.value);
}

function latestDay(days: string[]): string {
  return days.reduce((latest, day) => day > latest ? day : latest, "");
}

export function offsetDay(day: string, offset: number): string {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + offset);
  return date.toISOString().slice(0, 10);
}

function weekday(day: string) {
  return (new Date(`${day}T00:00:00Z`).getUTCDay() + 6) % 7;
}

export function coachAgenda(kept: CoachRecordView[], drafts: CoachRecordView[], activity: CoachActivity[], now: number, timeZone?: string) {
  const items = kept.flatMap(({ record }) => {
    if (record.due_at === null || record.due_at > now) return [];
    if (record.type === "decision" && record.status === "open") {
      return [{ id: `review:${record.id}`, recordId: record.id, action: "Review decision", title: record.title }];
    }
    if (record.type === "pain" && record.status === "unreflected") {
      return [{ id: `reflect:${record.id}`, recordId: record.id, action: "Reflect on pain", title: record.title }];
    }
    return [];
  });
  const result: Array<{ id: string; recordId?: string; title: string; action: string }> = [
    ...items.sort((a, b) => a.id.startsWith("review:") === b.id.startsWith("review:") ? 0 : a.id.startsWith("review:") ? -1 : 1),
  ];
  drafts.forEach(({ record }) => result.push({
    id: `draft:${record.id}`, recordId: record.id, action: "Review draft", title: record.title,
  }));

  const today = calendarDay(now, timeZone);
  const reviewDays = activity.filter(({ exercise }) => exercise === "weekly").map(({ day }) => day);
  const oldest = [...kept, ...drafts].reduce((min, { record }) => Math.min(min, record.created_at), Infinity);
  if (Number.isFinite(oldest)) {
    const latest = latestDay([calendarDay(oldest, timeZone), ...reviewDays]);
    if (latest <= offsetDay(today, -7)) {
      result.push({ id: "weekly", action: "Weekly review", title: "Look back at the last seven days" });
    }
  }
  return result;
}

export function coachGrid(today: string, activity: CoachActivity[], rhythm: CoachRhythm, records: CoachRecordView[], now: number, timeZone?: string) {
  const days = Array.from({ length: 7 }, (_, index) => offsetDay(today, index - 6));
  const done = new Set(activity.map(item => `${item.exercise}:${item.day}`));
  const selfImages = records.filter(({ record }) => record.type === "self_image" && record.status !== "retired");
  const hour = calendarHour(now, timeZone);
  const eventRecords = records.flatMap(({ record }) => {
    if (record.due_at === null || (record.type !== "pain" && record.type !== "decision")) return [];
    const exercise = record.type === "pain" ? "reflect" : "review";
    const source = activity.filter((item) => item.exercise === exercise && item.record_id === record.id);
    const resolved = record.status === "reflected" || record.status === "reviewed";
    return [{
      exercise,
      at: record.due_at,
      dueDay: calendarDay(record.due_at, timeZone),
      resolvedDay: resolved ? latestDay(source.map(item => item.day)) || calendarDay(record.updated_at, timeZone) : null,
    }];
  });
  const rows = COACH_EXERCISES.flatMap(([id, label]) => {
    const rule = rhythm.rules[id];
    const event = id === "reflect" || id === "review";
    if ((!rule || rule.per === "off") && !event && id !== "win" && id !== "dry_run") return [];
    if (id === "acted_as" && selfImages.length === 0) return [];
    const selfImageDay = id === "acted_as"
      ? calendarDay(Math.min(...selfImages.map(({ record }) => record.created_at)), timeZone)
      : "";
    const started = latestDay([rhythm.started ?? today, rhythm.since?.[id] ?? "", selfImageDay]);
    const evening = id === "evening" || id === "acted_as";
    const spillDay = evening && hour < 4 ? offsetDay(today, -1) : null;
    const cells = days.map((day) => {
      if (done.has(`${id}:${day}`)) return "Done";
      if (day < started) return "–";
      if (event) {
        const open = eventRecords.filter(record => record.exercise === id && record.dueDay <= day
          && (!record.resolvedDay || record.resolvedDay > day) && (day !== today || record.at <= now));
        if (open.some(record => offsetDay(record.dueDay, 2) <= day)) return "Missed";
        return day === today && open.length ? "Due" : "–";
      }
      if (!rule || rule.per === "off") return "–";
      if (rule.per === "day") {
        if (rhythm.rest_days.includes(weekday(day))) return "Rest";
        if (day === started && day !== today) return "–";
        return day === today || day === spillDay ? "Due" : "Missed";
      }
      const dayIndex = weekday(day);
      const weekStart = offsetDay(day, -dayIndex);
      const priorDone = Array.from({ length: dayIndex }, (_, index) => offsetDay(weekStart, index))
        .filter((prior) => done.has(`${id}:${prior}`)).length;
      const remaining = (rule.times ?? 1) - priorDone;
      if (day === today && remaining > 0 && 7 - dayIndex <= remaining * 2) return "Due";
      if (day !== today && dayIndex === 6 && weekStart >= started && remaining > 0) return "Missed";
      return "–";
    });
    const todayCell = cells[cells.length - 1];
    const timely = evening ? hour >= 18 || spillDay !== null : id === "morning" ? hour >= 5 && hour < 15 : true;
    const due = timely && (todayCell === "Due" || event && todayCell === "Missed"
      || spillDay !== null && cells[cells.length - 2] === "Due");
    const timelyCheckin = id === "morning" && hour >= 5 && hour < 12 || id === "evening" && timely;
    const priority = timelyCheckin ? 0 : todayCell === "Missed" ? 1
      : ({ quiet_room: 2, rehearse: 3, reflect: 4, review: 5, weekly: 6, acted_as: 7, morning: 8 } as Record<string, number>)[id] ?? 9;
    return [{ id, label, cells, due, priority }];
  });
  const next = rows.filter(row => row.due).sort((a, b) => a.priority - b.priority)[0] ?? null;
  return { days, rows, next };
}
