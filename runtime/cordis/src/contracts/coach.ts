export const DOMAIN = 'seraph.coach.v1' as const;
export const JOURNAL_OPERATIONS = [
  'importKeel', 'readRecord', 'searchRecords', 'keepDraft', 'moveToTrash',
  'listTrash', 'restoreTrash', 'deleteTrashed', 'emptyTrash', 'calibration',
] as const;

export interface CoachJournalFacade {
  readonly domain: typeof DOMAIN;
  readonly provider: 'python';
  readonly operations: typeof JOURNAL_OPERATIONS;
}
export interface SeraphCoach {
  describeJournal(): CoachJournalFacade;
}

declare module 'cordis' { interface Context { seraphCoach: SeraphCoach; } }
