import type { CoachActivity, CoachRecordView, CoachRhythm } from "../../lib/coachJournal";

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

export const MANUAL_EXERCISES = new Set<string>(["quiet_room", "acted_as", "dry_run", "pause", "forgive", "happiness"]);

export function calendarDay(now: number, timeZone?: string): string {
  const parts = new Intl.DateTimeFormat("en", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" })
    .formatToParts(now);
  return ["year", "month", "day"].map((kind) => parts.find((part) => part.type === kind)?.value).join("-");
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
    const latest = [calendarDay(oldest, timeZone), ...reviewDays].sort().reverse()[0];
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
  const rows = COACH_EXERCISES.flatMap(([id, label]) => {
    const rule = rhythm.rules[id];
    const event = id === "reflect" || id === "review";
    if ((!rule || rule.per === "off") && !event && id !== "win" && id !== "dry_run") return [];
    if (id === "acted_as" && selfImages.length === 0) return [];
    const selfImageDay = id === "acted_as"
      ? calendarDay(Math.min(...selfImages.map(({ record }) => record.created_at)), timeZone)
      : "";
    const started = [rhythm.started ?? today, rhythm.since[id] ?? "", selfImageDay].sort().reverse()[0];
    const cells = days.map((day) => {
      if (done.has(`${id}:${day}`)) return "Done";
      if (event) {
        const open = records.some(({ record }) => record.due_at !== null && record.due_at <= now
          && ((id === "reflect" && record.type === "pain" && record.status === "unreflected")
            || (id === "review" && record.type === "decision" && record.status === "open")));
        return day === today && open ? "Due" : "–";
      }
      if (!rule || rule.per === "off" || day < started) return "–";
      if (rhythm.rest_days.includes(weekday(day))) return "Rest";
      if (rule.per === "day") return day === today ? "Due" : "Missed";
      const weekStart = offsetDay(day, -weekday(day));
      const priorDone = Array.from({ length: weekday(day) }, (_, index) => offsetDay(weekStart, index))
        .filter((prior) => prior >= started && done.has(`${id}:${prior}`)).length;
      const daysLeft = Array.from({ length: 7 - weekday(day) }, (_, index) => offsetDay(day, index))
        .filter((next) => !rhythm.rest_days.includes(weekday(next))).length;
      const remaining = (rule.times ?? 1) - priorDone;
      if (remaining <= 0 || remaining < daysLeft) return "–";
      return day === today ? "Due" : "Missed";
    });
    return [{ id, label, cells }];
  });
  return { days, rows };
}
