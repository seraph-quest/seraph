import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, ROLES, type MailSeamFacade, type SeraphMail } from '../../contracts/mail.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: MailSeamFacade = Object.freeze({ domain: DOMAIN, roles: ROLES, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1333): it never forwards a call, starts a timer or executes work. */
export class SeraphMailService extends Service implements SeraphMail {
  constructor(ctx: Context) { super(ctx, 'seraphMail'); }
  describe(): MailSeamFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.mail.v1', provide: ['seraphMail'], apply(ctx) { new SeraphMailService(ctx); } };
}
