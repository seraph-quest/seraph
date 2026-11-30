import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type WebsocketInterfaceFacade, type SeraphWebsocket } from '../../contracts/websocket.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: WebsocketInterfaceFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only interface facade (#1208): it never forwards a call, starts a timer or executes work. */
export class SeraphWebsocketService extends Service implements SeraphWebsocket {
  constructor(ctx: Context) { super(ctx, 'seraphWebsocket'); }
  describe(): WebsocketInterfaceFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.websocket.v1', provide: ['seraphWebsocket'], apply(ctx) { new SeraphWebsocketService(ctx); } };
}
