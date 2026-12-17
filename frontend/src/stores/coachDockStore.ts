import { create } from "zustand";

import type { CoachRecordView, CoachTurnResult } from "../lib/coachContracts";

export type ChatDockMode = "assistant" | "coach";

export interface CoachCueAbout {
  id: string;
  revision: number;
  title?: string;
}

export interface CoachCue {
  text: string;
  key: number;
  about?: CoachCueAbout;
}

export interface CoachInlineRecord {
  messageId: string;
  view: CoachRecordView;
}

export interface CoachDockState {
  ownerKey: string | null;
  chatMode: ChatDockMode;
  activeThreadId: string | null;
  cue: CoachCue | null;
  latestTurn: CoachTurnResult | null;
  inlineRecord: CoachInlineRecord | null;
  journalVersion: number;
  bindOwner: (nextOwnerKey: string | null) => void;
  setChatMode: (chatMode: ChatDockMode) => void;
  openCoachThread: (threadId: string | null) => void;
  startCoachCue: (text: string, about?: CoachCueAbout) => void;
  clearCue: () => void;
  setLatestTurn: (latestTurn: CoachTurnResult | null) => void;
  setInlineRecord: (inlineRecord: CoachInlineRecord | null) => void;
  bumpJournalVersion: () => void;
  reset: () => void;
}

const INITIAL_STATE = {
  ownerKey: null as string | null,
  chatMode: "assistant" as ChatDockMode,
  activeThreadId: null as string | null,
  cue: null as CoachCue | null,
  latestTurn: null as CoachTurnResult | null,
  inlineRecord: null as CoachInlineRecord | null,
  journalVersion: 0,
};

/**
 * In-memory state for the Coach mode inside the persistent chat dock.
 * Intentionally excludes localStorage persistence so private Coach threads and
 * drafts never leak into browser storage.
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
  setChatMode: (chatMode) => set({ chatMode }),
  openCoachThread: (threadId) =>
    set((state) => ({
      chatMode: "coach",
      activeThreadId: threadId,
      cue: null,
      ...(state.activeThreadId !== threadId ? { latestTurn: null, inlineRecord: null } : {}),
    })),
  startCoachCue: (text, about) =>
    set((state) => ({
      chatMode: "coach",
      activeThreadId: null,
      latestTurn: null,
      inlineRecord: null,
      cue: {
        text,
        key: (state.cue?.key ?? 0) + 1,
        ...(about ? { about } : {}),
      },
    })),
  clearCue: () => set({ cue: null }),
  setLatestTurn: (latestTurn) => set({ latestTurn }),
  setInlineRecord: (inlineRecord) => set({ inlineRecord }),
  bumpJournalVersion: () => set((state) => ({ journalVersion: state.journalVersion + 1 })),
  reset: () => set({ ...INITIAL_STATE }),
}));
