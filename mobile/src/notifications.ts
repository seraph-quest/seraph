import * as Notifications from "expo-notifications";
import { dayKey, FOLLOW_UP_MINUTES, MIDDAY, type Settings, type TimeOfDay } from "./settingsModel";
import type { CheckinKind } from "./types";

/**
 * Morning and evening check-in pings. Local notifications only: scheduled on
 * the phone, no push server, no push token.
 *
 * - The two main pings repeat daily, so they keep coming even if the app isn't
 *   opened for weeks (that's who they're for).
 * - Follow-ups are one-off, for the next FOLLOW_UP_DAYS days, and get a fixed
 *   id per day so doing a check-in can cancel just that day's follow-up.
 * Everything is rebuilt on app start and whenever settings change.
 */

export const KINDS: CheckinKind[] = ["morning", "evening"];
export const FOLLOW_UP_DAYS = 7;

export interface PlannedNotification {
  /** Stable identifier: `checkin-morning`, `followup-evening-2026-12-09`, `midday-2026-12-09`. */
  id: string;
  kind: CheckinKind | "midday";
  followUp: boolean;
  /** The next time it fires. */
  at: Date;
  /** The main pings repeat every day at the same hour and minute. */
  repeatsDaily: boolean;
  /**
   * How many things were behind when this was planned. Only on today's one-off
   * notifications: they're rebuilt whenever the app opens, so the count is
   * never days old. Repeating pings and future days stay generic.
   */
  waiting?: number;
}

export type DoneToday = { morning: boolean; evening: boolean };

/** Until this hour an evening check-in still belongs to the day before (same rule as the server). */
export const EVENING_SPILLS_UNTIL_HOUR = 4;

/** The day a check-in done at `d` counts for: a 21:00 ping answered at 00:15 is last evening's. */
export function checkinDay(kind: CheckinKind, d: Date): Date {
  if (kind === "evening" && d.getHours() < EVENING_SPILLS_UNTIL_HOUR) return new Date(d.getTime() - (EVENING_SPILLS_UNTIL_HOUR + 1) * 3_600_000);
  return d;
}

/** What's done for scheduling from `now` on: after midnight, last evening's check-in says nothing about tonight's. */
export function doneForSchedule(now: Date, done: DoneToday): DoneToday {
  return now.getHours() < EVENING_SPILLS_UNTIL_HOUR ? { morning: done.morning, evening: false } : done;
}

export const mainId = (kind: CheckinKind) => `checkin-${kind}`;
export const followUpId = (kind: CheckinKind, day: Date) => `followup-${kind}-${dayKey(day)}`;

function at(day: Date, t: TimeOfDay, addMinutes = 0): Date {
  const d = new Date(day.getFullYear(), day.getMonth(), day.getDate(), t.hour, t.minute, 0, 0);
  if (addMinutes) d.setMinutes(d.getMinutes() + addMinutes);
  return d;
}

/** The next time `t` comes round, strictly after `now`. */
export function nextOccurrence(now: Date, t: TimeOfDay): Date {
  const today = at(now, t);
  if (today > now) return today;
  return at(new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1), t);
}

/**
 * What to schedule, soonest first. Pure: the same inputs always give the same plan.
 * `done` is about today: a check-in already done today gets no follow-up today.
 */
export function nextTriggers(now: Date, s: Settings, done: DoneToday, waiting = 0): PlannedNotification[] {
  const plan: PlannedNotification[] = [];
  if (s.midday && waiting > 0) {
    const when = at(now, MIDDAY);
    if (when > now) plan.push({ id: `midday-${dayKey(now)}`, kind: "midday", followUp: false, at: when, repeatsDaily: false, waiting });
  }
  for (const kind of KINDS) {
    const time = s[kind];
    plan.push({ id: mainId(kind), kind, followUp: false, at: nextOccurrence(now, time), repeatsDaily: true });
    if (!s.followUp) continue;
    for (let d = 0; d < FOLLOW_UP_DAYS; d++) {
      const day = new Date(now.getFullYear(), now.getMonth(), now.getDate() + d);
      if (d === 0 && done[kind]) continue;
      const when = at(day, time, FOLLOW_UP_MINUTES);
      if (when <= now) continue;
      plan.push({ id: followUpId(kind, day), kind, followUp: true, at: when, repeatsDaily: false, ...(d === 0 && waiting > 0 ? { waiting } : {}) });
    }
  }
  return plan.sort((a, b) => a.at.getTime() - b.at.getTime());
}

/** Where a tap on a check-in notification goes. */
export const checkinUrl = (kind: CheckinKind | "midday") => (kind === "midday" ? "seraph-coach://today" : `seraph-coach://today?checkin=${kind}`);

export interface NotificationText {
  title: string;
  body: string;
}

/** Reminder content is always generic. */
const things = (n: number) => (n === 1 ? "One thing is" : `${n} things are`);

export function notificationText(p: Pick<PlannedNotification, "kind" | "followUp" | "waiting">): NotificationText {
  if (p.kind === "midday") return { title: "Seraph Coach", body: `${things(p.waiting ?? 1)} waiting for you today. Two minutes?` };
  const title = p.kind === "morning" ? "Morning check-in" : "Evening check-in";
  if (p.followUp) {
    const base = p.kind === "morning" ? "Still time for two minutes before the day gets going." : "Still time to look back on today. Two minutes.";
    return { title, body: p.waiting ? `${base} ${things(p.waiting)} waiting.` : base };
  }
  return { title, body: p.kind === "morning" ? "Two minutes to set up the day." : "What stung today, and what went well?" };
}

/** Shows check-ins as banners even while Keel is open. Call once at startup. */
export function setForegroundHandler() {
  Notifications.setNotificationHandler({
    handleNotification: async () => ({ shouldShowBanner: true, shouldShowList: true, shouldPlaySound: true, shouldSetBadge: false }),
  });
}

/** Asks for permission to show local notifications (alerts and sound only). */
export async function ensurePermission(): Promise<boolean> {
  const current = await Notifications.getPermissionsAsync();
  if (current.granted) return true;
  if (!current.canAskAgain) return false;
  const asked = await Notifications.requestPermissionsAsync({ ios: { allowAlert: true, allowSound: true, allowBadge: false } });
  return asked.granted;
}

/**
 * Cancels everything this app scheduled and schedules the plan again.
 * `done` and `focus` are optional: without them, today's follow-ups are kept
 * and notifications stay generic.
 */
export async function scheduleCheckins(settings: Settings, opts: { done?: DoneToday; now?: Date; waiting?: number } = {}): Promise<PlannedNotification[]> {
  if (!(await ensurePermission())) return [];
  await Notifications.cancelAllScheduledNotificationsAsync();
  const now = opts.now ?? new Date();
  const plan = nextTriggers(now, settings, doneForSchedule(now, opts.done ?? { morning: false, evening: false }), opts.waiting ?? 0);
  for (const p of plan) {
    await Notifications.scheduleNotificationAsync({
      identifier: p.id,
      content: { ...notificationText(p), sound: true, data: { url: checkinUrl(p.kind), kind: p.kind } },
      trigger: p.repeatsDaily && p.kind !== "midday"
        ? { type: Notifications.SchedulableTriggerInputTypes.DAILY, hour: settings[p.kind].hour, minute: settings[p.kind].minute }
        : { type: Notifications.SchedulableTriggerInputTypes.DATE, date: p.at },
    });
  }
  return plan;
}

/** Doing a check-in: drop today's follow-up for it and clear its banner. */
export async function cancelTodaysFollowUp(kind: CheckinKind, now = new Date()) {
  // A late evening's follow-up can fall after midnight: it carries the previous day's id.
  const yesterday = new Date(now.getTime() - 24 * 60 * 60 * 1000);
  for (const day of [now, yesterday]) await Notifications.cancelScheduledNotificationAsync(followUpId(kind, day)).catch(() => {});
  const shown = await Notifications.getPresentedNotificationsAsync().catch(() => []);
  for (const n of shown) {
    if (n.request.content.data?.kind === kind) await Notifications.dismissNotificationAsync(n.request.identifier).catch(() => {});
  }
}

export async function cancelPhoneReminders() {
  await Notifications.cancelAllScheduledNotificationsAsync();
}
