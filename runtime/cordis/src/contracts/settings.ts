export const DOMAIN = 'seraph.settings.v1' as const;
/** The settings interface (#1208): /api/settings/*, /api/user/* and /api/vault/*. Python owns the routes
 * and every store; while this domain is Cordis-owned the routes are served only while this plugin is
 * composed and running. It has no methods, timers, queue or storage. */
export interface SettingsInterfaceFacade {
  readonly domain: typeof DOMAIN;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphSettings { describe(): SettingsInterfaceFacade; }
declare module 'cordis' { interface Context { seraphSettings: SeraphSettings; } }
