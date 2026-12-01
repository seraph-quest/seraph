export const DOMAIN = 'seraph.external-adapters.v1' as const;
/** The MCP external-adapter seam (#1331): the operator's configured MCP server clients, in ADR-026's
 * external-adapter trust tier. Python owns the clients, their connections, consent, approvals and audit;
 * while this domain is Cordis-owned a new MCP connection or tool call is admitted only while this plugin
 * is composed and running. It is optional: losing it degrades only MCP adapters. It has no methods,
 * timers, queue or storage. */
export const ROLES = Object.freeze(['call', 'connect'] as const);
export interface ExternalAdaptersSeamFacade {
  readonly domain: typeof DOMAIN;
  readonly roles: typeof ROLES;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphExternalAdapters { describe(): ExternalAdaptersSeamFacade; }
declare module 'cordis' { interface Context { seraphExternalAdapters: SeraphExternalAdapters; } }
