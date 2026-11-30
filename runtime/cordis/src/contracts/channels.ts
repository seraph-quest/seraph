export const DOMAIN = 'seraph.channels.v1' as const;
/** The channel interface (#1209): the Telegram channel (/api/telegram/*). Python owns the routes, the pairing and consent stores and the transport; this plugin only decides readiness. It is optional (required: false): if it is not composed only the channels stop, reported degraded with the fix. It has no methods, timers, queue or storage. */
export interface ChannelsInterfaceFacade {
  readonly domain: typeof DOMAIN;
  readonly required: false;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphChannels { describe(): ChannelsInterfaceFacade; }
declare module 'cordis' { interface Context { seraphChannels: SeraphChannels; } }
