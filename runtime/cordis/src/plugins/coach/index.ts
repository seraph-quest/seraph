import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, JOURNAL_OPERATIONS, type CoachJournalFacade, type SeraphCoach } from '../../contracts/coach.js';

const JOURNAL: CoachJournalFacade = Object.freeze({ domain: DOMAIN, provider: 'python', operations: JOURNAL_OPERATIONS });

class CoachService extends Service implements SeraphCoach {
  describeJournal(): CoachJournalFacade { return JOURNAL; }
  constructor(ctx: Context) { super(ctx, 'seraphCoach'); }
}

export function createPlugin(): Plugin.Object<Record<string, never>> {
  return {
    name: DOMAIN,
    inject: ['seraphState', 'seraphAuthority', 'seraphAudit', 'seraphGoals'],
    provide: ['seraphCoach'],
    apply(ctx) { new CoachService(ctx); },
  };
}
