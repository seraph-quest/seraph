import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type BrowserCapabilityFacade, type SeraphBrowser } from '../../contracts/browser.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: BrowserCapabilityFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1327): it never forwards a call, starts a timer or executes work. */
export class SeraphBrowserService extends Service implements SeraphBrowser {
  constructor(ctx: Context) { super(ctx, 'seraphBrowser'); }
  describe(): BrowserCapabilityFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.browser.v1', provide: ['seraphBrowser'], apply(ctx) { new SeraphBrowserService(ctx); } };
}
