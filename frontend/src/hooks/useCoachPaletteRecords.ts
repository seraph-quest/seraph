// Coach record search for the command palette (#1475, #1516): moved out of
// CockpitView with the split. It stays a CockpitView-level hook (not inside
// CommandPalette, which unmounts on close) so the last result for an unchanged
// query and owner is kept across palette close/reopen exactly as before.
import { useCallback } from "react";

import { useCoachRead } from "../components/coach/useCoachRead";
import { coachJournal } from "../lib/coachClient";

export interface CoachPaletteRecordsInputs {
  coachAvailable: boolean;
  paletteOpen: boolean;
  paletteQuery: string;
  attentionOwnerKey: string | null;
}

export function useCoachPaletteRecords({ coachAvailable, paletteOpen, paletteQuery, attentionOwnerKey }: CoachPaletteRecordsInputs) {
  const coachPaletteQuery = paletteQuery.trim().slice(0, 512);
  // attentionOwnerKey is a deliberate dependency: a new owner re-runs the search.
  const findCoachRecords = useCallback((signal: AbortSignal) => coachJournal.search(coachPaletteQuery, signal), [coachPaletteQuery, attentionOwnerKey]);
  return useCoachRead(coachAvailable && paletteOpen && coachPaletteQuery ? findCoachRecords : null, 0);
}
