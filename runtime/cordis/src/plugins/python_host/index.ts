import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type PythonHostFacade, type SeraphPythonHost } from '../../contracts/python_host.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: PythonHostFacade = Object.freeze({ domain: DOMAIN, timers: false, storage: false, executes: false });

/** Readiness-only interface facade (#1208): it never forwards a call, starts a timer or executes work. */
export class SeraphPythonHostService extends Service implements SeraphPythonHost {
  constructor(ctx: Context) { super(ctx, 'seraphPythonHost'); }
  describe(): PythonHostFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.python-host.v1', provide: ['seraphPythonHost'], apply(ctx) { new SeraphPythonHostService(ctx); } };
}
