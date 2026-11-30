export const DOMAIN = 'seraph.observer.v1' as const;
/** The observer interface (#1209): native daemon ingest, the screenshot-folder adapter, /api/observer/* and the selected-text companion routes. Python owns the routes, the pairing and consent stores and every adapter; this plugin only decides readiness. It is optional (required: false): if it is not composed only these adapters stop, reported degraded with the fix. It has no methods, timers, queue or storage. */
export interface ObserverInterfaceFacade {
  readonly domain: typeof DOMAIN;
  readonly required: false;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphObserver { describe(): ObserverInterfaceFacade; }
declare module 'cordis' { interface Context { seraphObserver: SeraphObserver; } }
