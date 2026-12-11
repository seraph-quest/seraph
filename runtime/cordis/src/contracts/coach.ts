export const DOMAIN = 'seraph.coach.v1' as const;

/** Readiness only. The optional service has no invocation methods in #1471. */
export interface SeraphCoach { readonly domain: typeof DOMAIN; }

declare module 'cordis' { interface Context { seraphCoach: SeraphCoach; } }
