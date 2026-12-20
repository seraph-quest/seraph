import { create } from "zustand";

export interface CoachDockState {
  ownerKey: string | null;
  journalVersion: number;
  pendingPrompt: string | null;
  pendingPromptKey: number;
  bindOwner: (nextOwnerKey: string | null) => void;
  queueCoachPrompt: (prompt: string) => void;
  consumeCoachPrompt: () => void;
  bumpJournalVersion: () => void;
  reset: () => void;
}

const INITIAL_STATE = {
  ownerKey: null as string | null,
  journalVersion: 0,
  pendingPrompt: null as string | null,
  pendingPromptKey: 0,
};

/**
 * In-memory coordination between Coach Journal actions and the single unified
 * Seraph conversation dock. Intentionally excludes localStorage persistence so
 * private Coach prompts never leak into browser storage.
 */
export const useCoachDockStore = create<CoachDockState>((set) => ({
  ...INITIAL_STATE,
  bindOwner: (nextOwnerKey) =>
    set((state) => {
      if (nextOwnerKey === null) {
        return state.ownerKey === null ? state : { ...INITIAL_STATE };
      }
      if (state.ownerKey !== null && state.ownerKey !== nextOwnerKey) {
        return { ...INITIAL_STATE, ownerKey: nextOwnerKey };
      }
      if (state.ownerKey === nextOwnerKey) {
        return state;
      }
      return { ownerKey: nextOwnerKey };
    }),
  queueCoachPrompt: (prompt) =>
    set((state) => ({
      pendingPrompt: prompt,
      pendingPromptKey: state.pendingPromptKey + 1,
    })),
  consumeCoachPrompt: () => set({ pendingPrompt: null }),
  bumpJournalVersion: () => set((state) => ({ journalVersion: state.journalVersion + 1 })),
  reset: () => set({ ...INITIAL_STATE }),
}));
