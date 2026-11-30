import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type SettingsInterfaceFacade, type SeraphSettings } from '../../contracts/settings.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: SettingsInterfaceFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only interface facade (#1208): it never forwards a call, starts a timer or executes work. */
export class SeraphSettingsService extends Service implements SeraphSettings {
  constructor(ctx: Context) { super(ctx, 'seraphSettings'); }
  describe(): SettingsInterfaceFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.settings.v1', provide: ['seraphSettings'], apply(ctx) { new SeraphSettingsService(ctx); } };
}
