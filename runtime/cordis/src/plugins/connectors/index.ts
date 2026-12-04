import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, METHODS, type ConnectorsSeamFacade, type SeraphConnectors } from '../../contracts/connectors.js';
import type { ScopedRequestClient } from '../../contracts/client.js';
import type { Json } from '../../protocol.js';

/** Readiness-only connector SDK seam facade (#1309): it never forwards a call, starts a timer or executes work. */
export class SeraphConnectorsService extends Service implements SeraphConnectors {
  private readonly facade: ConnectorsSeamFacade;
  constructor(ctx: Context, providers: Readonly<Record<string, string>>) {
    super(ctx, 'seraphConnectors');
    this.facade = Object.freeze({ domain: DOMAIN, methods: METHODS, providers: Object.freeze({ ...providers }),
      timers: false, storage: false, executes: false });
  }
  describe(): ConnectorsSeamFacade { return this.facade; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, Json>> {
  return { name: 'seraph.connectors.v1', provide: ['seraphConnectors'],
    apply(ctx, config) { new SeraphConnectorsService(ctx, (config?.providers ?? {}) as Record<string, string>); } };
}
