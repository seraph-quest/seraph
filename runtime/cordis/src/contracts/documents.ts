export const DOMAIN = 'seraph.documents.v1' as const;
/** The documents capability seam (#1330): the local document read, compare and render providers. Python
 * owns the providers, their children, consent, fencing and audit; while this domain is Cordis-owned a new
 * document child launches only while this plugin is composed and running. It is optional: losing it
 * degrades only documents. It has no methods, timers, queue or storage. */
export const ROLES = Object.freeze(['compare', 'read', 'render'] as const);
export interface DocumentsSeamFacade {
  readonly domain: typeof DOMAIN;
  readonly roles: typeof ROLES;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphDocuments { describe(): DocumentsSeamFacade; }
declare module 'cordis' { interface Context { seraphDocuments: SeraphDocuments; } }
