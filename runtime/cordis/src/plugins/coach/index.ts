import { Context, Service, type Plugin } from 'cordis';
import { DOMAIN, type SeraphCoach } from '../../contracts/coach.js';

class CoachService extends Service implements SeraphCoach {
  readonly domain = DOMAIN;
  constructor(ctx: Context) { super(ctx, 'seraphCoach'); }
}

export function createPlugin(): Plugin.Object<Record<string, never>> {
  return {
    name: DOMAIN,
    inject: ['seraphState'],
    provide: ['seraphCoach'],
    apply(ctx) { new CoachService(ctx); },
  };
}
