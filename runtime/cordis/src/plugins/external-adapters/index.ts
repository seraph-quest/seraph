import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, ROLES, type ExternalAdaptersSeamFacade, type SeraphExternalAdapters } from '../../contracts/external-adapters.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: ExternalAdaptersSeamFacade = Object.freeze({ domain: DOMAIN, roles: ROLES, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1331): it never forwards a call, starts a timer or contacts an MCP server. */
export class SeraphExternalAdaptersService extends Service implements SeraphExternalAdapters {
  constructor(ctx: Context) { super(ctx, 'seraphExternalAdapters'); }
  describe(): ExternalAdaptersSeamFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.external-adapters.v1', provide: ['seraphExternalAdapters'], apply(ctx) { new SeraphExternalAdaptersService(ctx); } };
}
