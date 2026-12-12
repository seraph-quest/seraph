import { coachRequest, type CoachKind, type CoachRecordView } from "./coachJournal";

export type CoachPrivacy = "verified" | "own_server" | "unverified";

export type CoachConversationStatus = {
  available: boolean;
  reason: string | null;
  privacy?: CoachPrivacy;
};

export type CoachTurnRequest = {
  thread_id: string;
  message_id: string;
  expected_revision: number;
  text: string;
  about_record_id?: string;
  about_record_revision?: number;
};

export type CoachProposal = {
  proposal_id: string;
  confirmation_digest: string;
  record: { type: CoachKind; title: string; status: string; data: Record<string, unknown> };
};

export type CoachTurnResult = {
  thread_id: string;
  message_id: string;
  revision: number;
  mode: string;
  reply: string;
  proposal: CoachProposal | null;
};

export const coachConversation = {
  status: async (signal: AbortSignal): Promise<CoachConversationStatus> => {
    const response = await coachRequest("/conversation/status", signal);
    const value: CoachConversationStatus = await response.json();
    return {
      available: value.available === true,
      reason: typeof value.reason === "string" ? value.reason : null,
      privacy: value.privacy === "verified" || value.privacy === "own_server" ? value.privacy : "unverified",
    };
  },
  send: async (turn: CoachTurnRequest, signal: AbortSignal): Promise<CoachTurnResult> => {
    const result = await (await coachRequest("/conversation/turns", signal, "POST", turn)).json() as CoachTurnResult;
    if (result.thread_id !== turn.thread_id || result.message_id !== turn.message_id
      || result.revision !== turn.expected_revision + 1 || typeof result.reply !== "string") {
      throw new Error("Coach returned an unexpected turn.");
    }
    return result;
  },
  confirm: async (proposal: CoachProposal, signal: AbortSignal): Promise<CoachRecordView> => {
    return (await coachRequest(`/conversation/proposals/${encodeURIComponent(proposal.proposal_id)}/confirm`,
      signal, "POST", { confirmation_digest: proposal.confirmation_digest })).json();
  },
};

export type CoachConversationService = typeof coachConversation;
