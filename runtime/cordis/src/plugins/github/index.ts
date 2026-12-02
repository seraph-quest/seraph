import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, ROLES, type GitHubSeamFacade, type SeraphGitHub } from '../../contracts/github.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: GitHubSeamFacade = Object.freeze({ domain: DOMAIN, roles: ROLES, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1335): it never forwards a call, starts a timer or executes work. */
export class SeraphGitHubService extends Service implements SeraphGitHub {
  constructor(ctx: Context) { super(ctx, 'seraphGitHub'); }
  describe(): GitHubSeamFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.github.v1', provide: ['seraphGitHub'], apply(ctx) { new SeraphGitHubService(ctx); } };
}
