export const DOMAIN = 'seraph.mail.v1' as const;
/** The mail capability seam (#1333): the Gmail source-read control and the exact-reply runtime (identity,
 * preview, send, read-only observation). Python owns the providers, consent, approvals, the send-once intent,
 * fencing and audit; while this domain is Cordis-owned new mail work is admitted only while this plugin is
 * composed and running. It is optional: losing it degrades only mail. It has no methods, timers, queue or
 * storage. */
export const ROLES = Object.freeze(['read', 'reply'] as const);
export interface MailSeamFacade {
  readonly domain: typeof DOMAIN;
  readonly roles: typeof ROLES;
  readonly timers: false;
  readonly storage: false;
  readonly executes: false;
}
export interface SeraphMail { describe(): MailSeamFacade; }
declare module 'cordis' { interface Context { seraphMail: SeraphMail; } }
