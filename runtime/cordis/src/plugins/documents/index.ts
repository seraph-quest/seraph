import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, ROLES, type DocumentsSeamFacade, type SeraphDocuments } from '../../contracts/documents.js';
import type { ScopedRequestClient } from '../../contracts/client.js';

const FACADE: DocumentsSeamFacade = Object.freeze({ domain: DOMAIN, roles: ROLES, timers: false, storage: false, executes: false });

/** Readiness-only capability seam facade (#1330): it never forwards a call, starts a timer or executes work. */
export class SeraphDocumentsService extends Service implements SeraphDocuments {
  constructor(ctx: Context) { super(ctx, 'seraphDocuments'); }
  describe(): DocumentsSeamFacade { return FACADE; }
}
export function createPlugin(_client: ScopedRequestClient): Plugin.Object<Record<string, never>> {
  return { name: 'seraph.documents.v1', provide: ['seraphDocuments'], apply(ctx) { new SeraphDocumentsService(ctx); } };
}
