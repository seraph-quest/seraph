export const DOMAIN = 'seraph.calendar.v1' as const;
/** The calendar capability seam (#1334): the Calendar connection verification, the consented event read and
 * calendar connection sync, and the exact owned-event reschedule runtime (identity, preview, conditional write,
 * read-only observation). Python owns the providers, consent, approvals, the write-once intent, fencing and
 * audit; while this domain is Cordis-owned new calendar work is admitted only while this plugin is composed and
 * running. It is optional: losing it degrades only calendar. It has no methods, timers, queue or storage. */
export const ROLES = Object.freeze(['control', 'read', 'reschedule'] as const);
export interface CalendarSeamFacade {
  readonly domain: typeof DOMAIN;
  readonly roles: typeof ROLES;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphCalendar { describe(): CalendarSeamFacade; }
declare module 'cordis' { interface Context { seraphCalendar: SeraphCalendar; } }
