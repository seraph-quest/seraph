// nextTriggers is pure; the native module is only used when scheduling.
jest.mock("expo-notifications", () => ({}));

import { checkinDay, doneForSchedule, followUpId, nextOccurrence, nextTriggers, notificationText, type PlannedNotification } from "../notifications";
import { DEFAULT_SETTINGS, type Settings } from "../settingsModel";

// Local-time constructors so the results don't depend on the machine's timezone.
const at = (d: number, h: number, m = 0) => new Date(2026, 11, d, h, m);
const notDone = { morning: false, evening: false };
const ids = (plan: PlannedNotification[]) => plan.map((p) => p.id);

describe("nextTriggers", () => {
  it("defaults: daily morning at 08:00 and evening at 21:00, each with a follow-up an hour later", () => {
    const plan = nextTriggers(at(9, 6), DEFAULT_SETTINGS, notDone);

    const morning = plan.find((p) => p.id === "checkin-morning")!;
    const evening = plan.find((p) => p.id === "checkin-evening")!;
    expect(morning).toMatchObject({ kind: "morning", repeatsDaily: true, followUp: false, at: at(9, 8) });
    expect(evening).toMatchObject({ kind: "evening", repeatsDaily: true, followUp: false, at: at(9, 21) });

    expect(plan.find((p) => p.id === followUpId("morning", at(9, 0)))).toMatchObject({ followUp: true, repeatsDaily: false, at: at(9, 9) });
    expect(plan.find((p) => p.id === followUpId("evening", at(9, 0)))).toMatchObject({ followUp: true, at: at(9, 22) });

    // Soonest first: today's pings, then the dated follow-ups for the coming days.
    expect(ids(plan).slice(0, 4)).toEqual(["checkin-morning", "followup-morning-2026-12-09", "checkin-evening", "followup-evening-2026-12-09"]);
    // Two daily pings plus a week of follow-ups for each: well under iOS's 64 pending.
    expect(plan).toHaveLength(2 + 7 * 2);
  });

  it("morning already done: no follow-up for this morning, but the evening and future days keep theirs", () => {
    const plan = nextTriggers(at(9, 8, 30), DEFAULT_SETTINGS, { morning: true, evening: false });
    expect(ids(plan)).not.toContain("followup-morning-2026-12-09");
    expect(ids(plan)).toContain("followup-evening-2026-12-09");
    expect(ids(plan)).toContain("followup-morning-2026-12-10");
  });

  it("morning not done yet, between the ping and its follow-up: the follow-up is still coming", () => {
    const plan = nextTriggers(at(9, 8, 30), DEFAULT_SETTINGS, notDone);
    expect(plan[0]).toMatchObject({ id: "followup-morning-2026-12-09", at: at(9, 9) });
  });

  it("after the evening time: the next ping is tomorrow's morning", () => {
    const plan = nextTriggers(at(9, 23, 15), DEFAULT_SETTINGS, notDone);
    expect(plan[0]).toMatchObject({ id: "checkin-morning", kind: "morning", at: at(10, 8) });
    expect(plan.find((p) => p.id === "checkin-evening")!.at).toEqual(at(10, 21));
    // Today's follow-ups have passed, so none are scheduled for today.
    expect(ids(plan).filter((id) => id.endsWith("2026-12-09"))).toEqual([]);
  });

  it("follow-up disabled: only the two daily pings", () => {
    const s: Settings = { ...DEFAULT_SETTINGS, followUp: false };
    const plan = nextTriggers(at(9, 6), s, notDone);
    expect(ids(plan)).toEqual(["checkin-morning", "checkin-evening"]);
    expect(plan.every((p) => p.repeatsDaily && !p.followUp)).toBe(true);
  });

  it("uses the chosen times", () => {
    const s: Settings = { ...DEFAULT_SETTINGS, morning: { hour: 6, minute: 45 }, evening: { hour: 22, minute: 10 } };
    const plan = nextTriggers(at(9, 7), s, notDone);
    expect(plan.find((p) => p.id === "checkin-morning")!.at).toEqual(at(10, 6, 45));
    expect(plan.find((p) => p.id === "followup-morning-2026-12-09")!.at).toEqual(at(9, 7, 45));
    expect(plan.find((p) => p.id === "followup-evening-2026-12-09")!.at).toEqual(at(9, 23, 10));
  });

  it("crosses month ends", () => {
    const plan = nextTriggers(new Date(2026, 11, 31, 23, 30), DEFAULT_SETTINGS, notDone);
    expect(plan[0].at).toEqual(new Date(2027, 0, 1, 8));
    expect(plan[1].id).toBe("followup-morning-2027-01-01");
  });
});

describe("nextOccurrence", () => {
  it("is strictly after now", () => {
    expect(nextOccurrence(at(9, 8), { hour: 8, minute: 0 })).toEqual(at(10, 8));
    expect(nextOccurrence(at(9, 7, 59), { hour: 8, minute: 0 })).toEqual(at(9, 8));
  });
});

describe("notificationText", () => {
  it("uses generic notification content", () => {
    expect(notificationText({ kind: "morning", followUp: false })).toEqual({ title: "Morning check-in", body: "Two minutes to set up the day." });
  });
});

describe("after midnight", () => {
  it("an evening check-in at 00:15 counts for the evening before, and tonight's follow-up still comes", () => {
    expect(checkinDay("evening", at(10, 0, 15)).getDate()).toBe(9);
    expect(checkinDay("morning", at(10, 0, 15)).getDate()).toBe(10);
    const plan = nextTriggers(at(10, 0, 15), DEFAULT_SETTINGS, doneForSchedule(at(10, 0, 15), { morning: false, evening: true }));
    expect(ids(plan)).toContain(followUpId("evening", at(10, 12)));
  });
});

describe("midday nudge and waiting counts", () => {
  it("something behind before 13:00: one midday nudge today, with the count, and the count on today's follow-ups only", () => {
    const plan = nextTriggers(at(9, 10), DEFAULT_SETTINGS, { morning: true, evening: false }, 2);
    const midday = plan.find((p) => p.kind === "midday")!;
    expect(midday).toMatchObject({ id: "midday-2026-12-09", at: at(9, 13), repeatsDaily: false, waiting: 2 });
    expect(notificationText(midday).body).toBe("2 things are waiting for you today. Two minutes?");
    expect(plan.find((p) => p.id === "followup-evening-2026-12-09")!.waiting).toBe(2);
    expect(plan.find((p) => p.id === "followup-evening-2026-12-10")!.waiting).toBeUndefined();
    // The repeating pings stay generic: they'd still say "2" days from now.
    expect(plan.find((p) => p.id === "checkin-evening")!.waiting).toBeUndefined();
  });

  it("nothing behind, after 13:00, or turned off: no midday nudge", () => {
    expect(nextTriggers(at(9, 10), DEFAULT_SETTINGS, notDone, 0).some((p) => p.kind === "midday")).toBe(false);
    expect(nextTriggers(at(9, 14), DEFAULT_SETTINGS, notDone, 3).some((p) => p.kind === "midday")).toBe(false);
    expect(nextTriggers(at(9, 10), { ...DEFAULT_SETTINGS, midday: false }, notDone, 3).some((p) => p.kind === "midday")).toBe(false);
  });

  it("a follow-up with one thing waiting says so", () => {
    expect(notificationText({ kind: "evening", followUp: true, waiting: 1 }).body).toBe("Still time to look back on today. Two minutes. One thing is waiting.");
  });
});
