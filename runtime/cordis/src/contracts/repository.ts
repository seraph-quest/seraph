export const DOMAIN = 'seraph.repository.v1' as const;
/** The repository-work capability seam (#1328, ADR-036 §5): an optional seraph-capabilities domain. Python keeps
 * the repository provider (the repo supervisor, iteration execution, source publication and their recovery);
 * consent, grants, the job ledger and audit stay with seraph-trust. This plugin only decides readiness: it has no
 * methods, timers, queue or storage, and the reviewed profile lists it as optional, so losing it blocks only
 * repository work. */
export interface RepositoryCapabilityFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphRepository { describe(): RepositoryCapabilityFacade; }
declare module 'cordis' { interface Context { seraphRepository: SeraphRepository; } }
