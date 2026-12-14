import { describe, expect, it } from "vitest";

import type { CoachRecordView, CoachRhythm } from "../../lib/coachContracts";
import { calendarDay, coachAgenda, coachGrid } from "./coachProgress";

const now = Date.parse("2026-12-11T01:00:00Z");
const tz = "Europe/Warsaw";
const rhythm: CoachRhythm = {
  rules: { morning: { per: "day", times: null }, evening: { per: "day", times: null }, weekly: { per: "week", times: 1 } },
  rest_days: [], started: "2026-12-08", since: {},
};

function pain(dueAt: number, confirmed: 0 | 1 = 1): CoachRecordView {
  return { revision: 1, record: {
    id: confirmed ? "open-pain" : "draft", title: "A missed signal", type: "pain", status: "unreflected",
    data: "{}", confirmed, due_at: dueAt, thread_id: null,
    created_at: Date.parse("2026-12-01T12:00Z"), updated_at: now,
  } };
}

describe("Coach progress", () => {
  it("uses the workspace calendar day and follows evening spill without punishing the first rhythm day", () => {
    const grid = coachGrid(calendarDay(now, tz), [], rhythm, [], now, tz);
    const evening = grid.rows.find(({ id }) => id === "evening");
    expect(evening?.cells).toEqual(["–", "–", "–", "–", "Missed", "Due", "Due"]);
    expect(grid.rows.find(({ id }) => id === "morning")?.cells).toEqual(["–", "–", "–", "–", "Missed", "Missed", "Due"]);
    expect(grid.next?.id).toBe("evening");
    expect(calendarDay(Date.parse("2026-12-11T23:10:00Z"), tz)).toBe("2026-12-12");
  });

  it("uses the Keel weekly pace and only counts a missed weekly target on its last day", () => {
    const review = coachGrid(calendarDay(now, tz), [], rhythm, [], now, tz);
    const weekly = review.rows.find(({ id }) => id === "weekly");
    expect(weekly?.cells).toEqual(["–", "–", "–", "–", "–", "–", "–"]);
    const weekend = Date.parse("2026-12-12T12:00:00Z");
    expect(coachGrid(calendarDay(weekend, tz), [], rhythm, [], weekend, tz).rows.find(({ id }) => id === "weekly")
      ?.cells[6]).toBe("Due");
  });

  it("only lists cooled pains and uses weekly completion activity to leave a recent review off Home", () => {
    expect(coachAgenda([pain(now + 1000)], [pain(now, 0)], [{ id: "activity1", exercise: "weekly", day: "2026-12-10", at: Date.parse("2026-12-10T12:00:00Z"), record_id: null, thread_id: null }], now, tz)
      .map(({ id }) => id)).toEqual(["draft:draft"]);
    expect(coachAgenda([pain(now - 1000)], [], [], now, tz).map(({ id }) => id)).toEqual(["reflect:open-pain", "weekly"]);
  });

  it("shows overdue event cells only after the two-day grace period", () => {
    const events = [pain(Date.parse("2026-12-09T12:00:00Z"))];
    const grid = coachGrid(calendarDay(now, tz), [], rhythm, events, now, tz);
    expect(grid.rows.find(({ id }) => id === "reflect")?.cells).toEqual(["–", "–", "–", "–", "–", "–", "Missed"]);
  });
});
