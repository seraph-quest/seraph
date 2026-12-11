import type { ResolvedPreset } from './agent_presets.js';

export const DOMAIN = 'seraph.coach.v1' as const;

/** The opt-in provider owns Coach's preset. Resolving it grants no authority. */
export interface SeraphCoach {
  readonly domain: typeof DOMAIN;
  resolvePreset(preset_id: string): ResolvedPreset | undefined;
}

declare module 'cordis' { interface Context { seraphCoach: SeraphCoach; } }
