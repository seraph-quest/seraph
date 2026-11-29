export const DOMAIN = 'seraph.http.v1' as const;
/** The HTTP interface (#1208): every create_app route outside settings, WebSocket and management. Python
 * owns the routers, auth, CORS and Host/Origin checks on the documented port; this plugin only decides
 * readiness. It has no methods, timers, queue or storage. */
export interface HttpInterfaceFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphHttp { describe(): HttpInterfaceFacade; }
declare module 'cordis' { interface Context { seraphHttp: SeraphHttp; } }
