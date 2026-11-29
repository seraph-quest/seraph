export const DOMAIN = 'seraph.websocket.v1' as const;
/** The WebSocket interface (#1208): /ws/chat and /ws/work-board/events. Python owns the endpoints and
 * their turn workers; this plugin only decides readiness. It has no methods, timers, queue or storage. */
export interface WebsocketInterfaceFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphWebsocket { describe(): WebsocketInterfaceFacade; }
declare module 'cordis' { interface Context { seraphWebsocket: SeraphWebsocket; } }
