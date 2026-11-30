import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type ChannelsInterfaceFacade, type SeraphChannels } from '../../contracts/channels.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: ChannelsInterfaceFacade = Object.freeze({ domain: DOMAIN, required: false, timers: false, storage: false, executes: false });

/** Optional readiness-only adapter interface (#1209): it never forwards a call, starts a timer or executes work. */
export class SeraphChannelsService extends Service implements SeraphChannels {
  constructor(ctx: Context) { super(ctx, 'seraphChannels'); }
  describe(): ChannelsInterfaceFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.channels.v1', provide: ['seraphChannels'], apply(ctx) { new SeraphChannelsService(ctx); } };
}
