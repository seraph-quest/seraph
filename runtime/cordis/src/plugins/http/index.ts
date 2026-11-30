import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type HttpInterfaceFacade, type SeraphHttp } from '../../contracts/http.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: HttpInterfaceFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only interface facade (#1208): it never forwards a call, starts a timer or executes work. */
export class SeraphHttpService extends Service implements SeraphHttp {
  constructor(ctx: Context) { super(ctx, 'seraphHttp'); }
  describe(): HttpInterfaceFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.http.v1', provide: ['seraphHttp'], apply(ctx) { new SeraphHttpService(ctx); } };
}
