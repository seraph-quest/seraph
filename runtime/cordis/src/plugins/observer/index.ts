import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type ObserverInterfaceFacade, type SeraphObserver } from '../../contracts/observer.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: ObserverInterfaceFacade = Object.freeze({ domain: DOMAIN, required: false, timers: false, storage: false, executes: false });

/** Optional readiness-only adapter interface (#1209): it never forwards a call, starts a timer or executes work. */
export class SeraphObserverService extends Service implements SeraphObserver {
  constructor(ctx: Context) { super(ctx, 'seraphObserver'); }
  describe(): ObserverInterfaceFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.observer.v1', provide: ['seraphObserver'], apply(ctx) { new SeraphObserverService(ctx); } };
}
