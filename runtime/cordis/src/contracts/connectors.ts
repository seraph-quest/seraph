export const DOMAIN = 'seraph.connectors.v1' as const;
/** The connector SDK seam (#1309): one service definition whose providers are the reviewed app connectors
 * (Gmail, Calendar, GitHub, Forgejo, later Slack and Microsoft 365). Each provider ships a closed
 * seraph-connector-manifest.v1 manifest; the profile config maps each composed connector id to that manifest's
 * sha256, and Python refuses to boot a profile whose manifest is missing, invalid or changed. Python owns the
 * providers, grants, exact approvals, the send-once intent, the vault, fencing and audit. It is optional: losing
 * it degrades only connectors. It has no service methods, timers, queue or storage. */
export const METHODS = Object.freeze(['manifest', 'read', 'draft', 'send'] as const);
/** Reviewed connector providers (mirror of backend/src/connectors/manifest.py ``CONNECTOR_PROVIDERS``). #1553 M1. */
export const CONNECTOR_PROVIDERS: readonly string[] = Object.freeze(['forgejo', 'github', 'gmail', 'google_calendar']);
export interface ConnectorsSeamFacade {
  readonly domain: typeof DOMAIN;
  readonly methods: typeof METHODS;
  /** Connector id -> manifest sha256, as the reviewed profile composes it. */
  readonly providers: Readonly<Record<string, string>>;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphConnectors { describe(): ConnectorsSeamFacade; }
declare module 'cordis' { interface Context { seraphConnectors: SeraphConnectors; } }
