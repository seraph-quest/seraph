export const DOMAIN = 'seraph.python-host.v1' as const;
/** The Python provider-worker host (#1208, design #1026 §2). Pinned and never transferable: Python hosts the
 * worker process, its workspace lock and the mandatory providers. Phase 1 (#1207) has no activation frame,
 * so this plugin only proves that the reviewed host plugin is composed; it never spawns, stores or executes.
 * The managed entry (src/managed.ts, #1210) starts the worker; this plugin only reports it. */
export interface PythonHostFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphPythonHost { describe(): PythonHostFacade; }
declare module 'cordis' { interface Context { seraphPythonHost: SeraphPythonHost; } }
