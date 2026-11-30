export const DOMAIN = 'seraph.browser.v1' as const;
/** The browser capability seam (#1327, ADR-036 §5): an optional seraph-capabilities domain. Python keeps the
 * browser provider (sessions, the pinned transport, DOM/page-state execution); consent, grants, the job ledger
 * and audit stay with seraph-trust. This plugin only decides readiness: it has no methods, timers, queue or
 * storage, and the reviewed profile lists it as optional, so losing it blocks only browser capability. */
export interface BrowserCapabilityFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphBrowser { describe(): BrowserCapabilityFacade; }
declare module 'cordis' { interface Context { seraphBrowser: SeraphBrowser; } }
