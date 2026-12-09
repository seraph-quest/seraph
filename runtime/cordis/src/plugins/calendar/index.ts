import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, ROLES, type CalendarSeamFacade, type SeraphCalendar } from '../../contracts/calendar.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: CalendarSeamFacade = Object.freeze({ domain: DOMAIN, roles: ROLES, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1334): it never forwards a call, starts a timer or executes work. */
export class SeraphCalendarService extends Service implements SeraphCalendar {
  constructor(ctx: Context) { super(ctx, 'seraphCalendar'); }
  describe(): CalendarSeamFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.calendar.v1', provide: ['seraphCalendar'], apply(ctx) { new SeraphCalendarService(ctx); } };
}
