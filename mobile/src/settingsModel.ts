/** Pure settings shape and defaults: no storage, no native modules (safe to import in tests). */

export interface TimeOfDay {
  hour: number;
  minute: number;
}

export interface Settings {
  morning: TimeOfDay;
  evening: TimeOfDay;
  /** One more gentle ping 60 minutes later if the check-in isn't done. */
  followUp: boolean;
  /** One nudge at MIDDAY when something was behind at the last refresh (a count, never journal text). */
  midday: boolean;
}

export const DEFAULT_SETTINGS: Settings = {
  morning: { hour: 8, minute: 0 },
  evening: { hour: 21, minute: 0 },
  followUp: true,
  midday: true,
};

export const FOLLOW_UP_MINUTES = 60;
export const MIDDAY: TimeOfDay = { hour: 13, minute: 0 };

export function fmtTime(t: TimeOfDay): string {
  return `${String(t.hour).padStart(2, "0")}:${String(t.minute).padStart(2, "0")}`;
}

/** "8:05", "08:05", "21.30" → TimeOfDay, or null. */
export function parseTime(s: string): TimeOfDay | null {
  const m = /^\s*(\d{1,2})[:.](\d{2})\s*$/.exec(s);
  if (!m) return null;
  const hour = Number(m[1]);
  const minute = Number(m[2]);
  return hour < 24 && minute < 60 ? { hour, minute } : null;
}

/** Local calendar day, e.g. "2026-12-09". */
export function dayKey(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
