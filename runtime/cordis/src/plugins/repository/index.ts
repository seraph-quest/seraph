import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type RepositoryCapabilityFacade, type SeraphRepository } from '../../contracts/repository.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: RepositoryCapabilityFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1328): it never forwards a call, starts a timer or executes work. */
export class SeraphRepositoryService extends Service implements SeraphRepository {
  constructor(ctx: Context) { super(ctx, 'seraphRepository'); }
  describe(): RepositoryCapabilityFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.repository.v1', provide: ['seraphRepository'], apply(ctx) { new SeraphRepositoryService(ctx); } };
}
