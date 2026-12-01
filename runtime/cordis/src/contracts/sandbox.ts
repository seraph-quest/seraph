export const DOMAIN = 'seraph.sandbox.v1' as const;
/** The sandbox, process and tool-package capability seam (#1329, ADR-036 §5): an optional seraph-capabilities
 * domain. Python keeps the provider (the process runtime manager, run_command capture and the tool-package
 * supervisor); consent, approvals, the job ledger and audit stay with seraph-trust. This plugin only decides
 * readiness: it has no methods, timers, queue or storage, and the reviewed profile lists it as optional, so losing
 * it blocks only process and tool-package execution. */
export interface SandboxCapabilityFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphSandbox { describe(): SandboxCapabilityFacade; }
declare module 'cordis' { interface Context { seraphSandbox: SeraphSandbox; } }
