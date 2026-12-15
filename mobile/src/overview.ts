import { EXERCISES, GRACE_DAYS, SPILLS, type Exercise } from "./exercises";
import { dayKey } from "./settingsModel";
import type { Activity, RecordView, Rhythm } from "./contract";
import type { Cell, Overview, Step } from "./types";

export function shiftDay(day: string, offset: number): string {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + offset);
  return date.toISOString().slice(0, 10);
}

function weekday(day: string) {
  return (new Date(`${day}T00:00:00Z`).getUTCDay() + 6) % 7;
}

export function startExercise(exercise: Exercise): Step {
  const start = "prompt" in exercise.start
    ? exercise.start
    : { prompt: `I want to ${exercise.label.toLowerCase()}.`, mode: "auto" as const };
  return { exercise: exercise.id, text: exercise.label, ...start };
}

export function overview(now: Date, activity: Activity[], rhythm: Rhythm, records: RecordView[]): Overview {
  const today = dayKey(now);
  const yesterday = shiftDay(today, -1);
  const days = Array.from({ length: 7 }, (_, index) => shiftDay(today, index - 6));
  const done = new Set(activity.map(item => `${item.exercise}:${item.day}`));
  const selfImages = records.filter(({ record }) => record.type === "self_image" && record.confirmed && record.status !== "retired");
  const steps: Step[] = [];
  const rows = EXERCISES.flatMap((exercise): Overview["rows"] => {
    const { id, label, book, track } = exercise;
    const event = id === "reflect" || id === "review";
    const rule = rhythm.rules[id];
    if ((!rule || rule.per === "off") && !event && id !== "win" && id !== "dry_run") return [];
    if (id === "acted_as" && selfImages.length === 0) return [];
    const selfImageDay = id === "acted_as"
      ? dayKey(new Date(Math.min(...selfImages.map(({ record }) => record.created_at))))
      : "";
    const start = [rhythm.started ?? today, rhythm.since?.[id] ?? "", selfImageDay].sort().at(-1) ?? today;
    const pending = event ? records.filter(({ record }) => record.confirmed && record.due_at !== null && (
      (id === "reflect" && record.type === "pain" && record.status === "unreflected") ||
      (id === "review" && record.type === "decision" && record.status === "open")
    )).map(({ record }) => record) : [];
    const cells = days.map((day): Cell => {
      if (done.has(`${id}:${day}`)) return "done";
      if (day < start) return "none";
      if (event) {
        const eligible = pending.some(record => dayKey(new Date(record.due_at!)) <= day &&
          (day !== today || record.due_at! <= now.getTime()));
        const overdue = pending.some(record => shiftDay(dayKey(new Date(record.due_at!)), GRACE_DAYS) <= day);
        return overdue ? "missed" : day === today && eligible ? "due" : "none";
      }
      if (!rule || rule.per === "off") return "none";
      if (rhythm.rest_days.includes(weekday(day))) return "rest";
      if (day === start && day !== today) return "none";
      if (rule.per === "day") {
        return day === today || (day === yesterday && now.getHours() < 4 && SPILLS.includes(id)) ? "due" : "missed";
      }
      const weekDay = weekday(day);
      const weekStart = shiftDay(day, -weekDay);
      const earlier = Array.from({ length: weekDay }, (_, index) => shiftDay(weekStart, index))
        .filter(prior => prior >= start && done.has(`${id}:${prior}`)).length;
      const slots = Array.from({ length: 7 - weekDay }, (_, index) => weekDay + index)
        .filter(next => !rhythm.rest_days.includes(next)).length;
      const remaining = (rule.times ?? 1) - earlier;
      if (remaining <= 0 || remaining < slots) return "none";
      return day === today ? "due" : "missed";
    });
    const last = cells.at(-1), count = cells.filter(cell => cell === "done").length;
    if (last === "due" || last === "missed") steps.push(startExercise(exercise));
    const tone = last === "missed" ? "behind" : last === "due" ? "due" : track === "free" ? "quiet" : "ok";
    return [{ id, label, book, cells, summary: `${count} of the last 7 days`, tone }];
  });
  return { today, days, rows, behind: steps, next: steps[0] };
}
