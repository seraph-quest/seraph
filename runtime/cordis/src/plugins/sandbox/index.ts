import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type SandboxCapabilityFacade, type SeraphSandbox } from '../../contracts/sandbox.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: SandboxCapabilityFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1329): it never forwards a call, starts a timer or spawns a process. */
export class SeraphSandboxService extends Service implements SeraphSandbox {
  constructor(ctx: Context) { super(ctx, 'seraphSandbox'); }
  describe(): SandboxCapabilityFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.sandbox.v1', provide: ['seraphSandbox'], apply(ctx) { new SeraphSandboxService(ctx); } };
}
