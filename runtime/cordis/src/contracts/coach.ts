import type { ResolvedPreset } from './agent_presets.js';

export const DOMAIN = 'seraph.coach.v1' as const;
export const JOURNAL_OPERATIONS = [
  'importKeel', 'readRecord', 'searchRecords', 'createRecord', 'recordVersion', 'updateRecord', 'listRecords', 'recordHistory', 'listThreads', 'readThread',
  'addPractice', 'addPrincipleOutcome', 'activityBetween', 'markExerciseDone', 'rhythm', 'setRhythm', 'keepDraft', 'moveToTrash',
  'checkinPreferences', 'setCheckinPreferences', 'checkinAnswer', 'morningFocus',
  'listTrash', 'restoreTrash', 'deleteTrashed', 'emptyTrash', 'calibration',
  'workEvidenceSettings', 'setWorkEvidenceSource', 'workEvidence',
] as const;

export interface CoachJournalFacade {
  readonly domain: typeof DOMAIN;
  readonly provider: 'python';
  readonly operations: typeof JOURNAL_OPERATIONS;
}
export interface SeraphCoach {
  describeJournal(): CoachJournalFacade;
  resolvePreset(preset_id: string): ResolvedPreset | undefined;
}

declare module 'cordis' { interface Context { seraphCoach: SeraphCoach; } }
