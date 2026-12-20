import type { ResolvedPreset } from '../../contracts/agent_presets.js';
import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, JOURNAL_OPERATIONS, type CoachJournalFacade, type SeraphCoach } from '../../contracts/coach.js';

import { presetDigest } from '../agent_presets/index.js';

const JOURNAL: CoachJournalFacade = Object.freeze({ domain: DOMAIN, provider: 'python', operations: JOURNAL_OPERATIONS });

const COACH_PRESET = {
  schema_version: 1,
  preset_id: 'coach.conversation',
  // Existing generic chat admits only "interactive" or "child". A Coach
  // caller must bind the current Coach owner and the verified text route.
  kind: 'coach',
  context_purpose: 'coach_conversation',
  runtime_path: 'chat_agent',
  temperature: '0.3',
  max_tokens: 'min(settings,1000)',
  max_steps: 4,
  tools: [
    'save_pain', 'save_issue', 'save_principle', 'record_principle_outcome',
    'save_decision', 'review_decision', 'save_goal', 'save_self_image',
    'save_win', 'log_practice', 'log_exercise', 'set_rhythm',
    'search_records', 'complete_weekly_review',
  ],
  prompt_sections: ['coach_approach', 'coach_conversation'],
  output_contract: 'coach_validated_question',
};

class CoachService extends Service implements SeraphCoach {
  describeJournal(): CoachJournalFacade { return JOURNAL; }
  constructor(ctx: Context) { super(ctx, 'seraphCoach'); }
  resolvePreset(preset_id: string): ResolvedPreset | undefined {
    if (preset_id !== COACH_PRESET.preset_id) return undefined;
    return { preset: structuredClone(COACH_PRESET), digest: presetDigest(COACH_PRESET) };
  }
}

export function createPlugin(): Plugin.Object<Record<string, never>> {
  return {
    name: DOMAIN,
    inject: ['seraphState', 'seraphAuthority', 'seraphAudit', 'seraphGoals'],
    provide: ['seraphCoach'],
    apply(ctx) { new CoachService(ctx); },
  };
}
