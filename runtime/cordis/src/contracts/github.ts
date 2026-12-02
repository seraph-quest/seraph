export const DOMAIN = 'seraph.github.v1' as const;
/** The GitHub execution capability seam (#1335): the operator's local gh activity reader, the bounded GitHub
 * issue/PR source reads and the follow-through issue/comment publication. Repository publication stays with
 * seraph.repository.v1 and MCP GitHub adapters with seraph.external-adapters.v1. Python owns the providers,
 * consent, approvals, the durable job ledger, fencing and audit; while this domain is Cordis-owned new GitHub
 * work is admitted only while this plugin is composed and running. It is optional: losing it degrades only
 * GitHub execution. It has no methods, timers, queue or storage. */
export const ROLES = Object.freeze(['activity', 'source', 'publication'] as const);
export interface GitHubSeamFacade {
  readonly domain: typeof DOMAIN;
  readonly roles: typeof ROLES;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphGitHub { describe(): GitHubSeamFacade; }
declare module 'cordis' { interface Context { seraphGitHub: SeraphGitHub; } }
