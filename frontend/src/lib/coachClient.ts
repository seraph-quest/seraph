/**
 * Runtime Coach HTTP client for the cockpit (#1519 follow-up).
 *
 * Request and response shapes are the generated contract's: every body this
 * module sends is checked against its generated request type with
 * `satisfies`, and every type used here comes from the generated client (via
 * coachContracts.ts) or is inferred from this module's own service objects. This file carries the runtime behaviour the
 * cockpit uses; it replaces the hand-written shape sets in the former
 * coachJournal.ts and coachConversation.ts, so the generated client is the
 * only shape set. The request/response behaviour is unchanged.
 */
import { API_URL } from "../config/constants";
import { apiFetch } from "./api";
import type {
  CoachActivity,
  CoachConfirmationRequest,
  CoachConversationStatus,
  CoachDeleteRequest,
  CoachDeleteResult,
  CoachEmptyTrashRequest,
  CoachEmptyTrashResult,
  CoachExerciseDoneRequest,
  CoachKeepRequest,
  CoachKind,
  CoachOutcomeRequest,
  CoachProposal,
  CoachRecord,
  CoachRecordInput,
  CoachRecordUpdate,
  CoachRecordView,
  CoachRestoreRequest,
  CoachRhythm,
  CoachSearchRequest,
  CoachThread,
  CoachThreadSummary,
  CoachThreadView,
  CoachTrashItem,
  CoachTrashSnapshot,
  CoachTurnRequest,
  CoachTurnResult,
} from "./coachContracts";

export class CoachRequestError extends Error {
  constructor(readonly status: number, readonly code: string) {
    super(code);
  }
}

async function coachRequest(path: string, signal: AbortSignal, method = "GET", body?: unknown): Promise<Response> {
  const response = await apiFetch(`${API_URL}/api/coach${path}`, {
    method,
    signal,
    cache: "no-store",
    ...(body === undefined ? {} : {
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new CoachRequestError(response.status, failure?.detail?.code ?? "coach_request_failed");
  }
  return response;
}

/**
 * The record update the editor sends: the generated RecordUpdate, except that
 * `type` is the record's own type as read. A goal record's type is outside
 * RecordUpdate's kinds, so the backend refuses such a save with 422
 * coach_request_invalid, exactly as before the contract was declared.
 */
type SavedRecordUpdate = Omit<CoachRecordUpdate, "type"> & { type: CoachRecord["type"] };

async function request<T>(path: string, signal: AbortSignal, method = "GET", body?: unknown): Promise<T> {
  const response = await coachRequest(`/journal${path}`, signal, method, body);
  return response.json();
}

export const coachJournal = {
  logPain: (text: string, intensity: number, dueAt: number, signal: AbortSignal) => request<CoachRecordView>(
    "/records", signal, "POST",
    { type: "pain", title: text, status: "unreflected", due_at: dueAt, data: { intensity } } satisfies CoachRecordInput,
  ),
  records: (signal: AbortSignal, kind?: CoachKind, drafts = false) => request<CoachRecordView[]>(
    drafts ? "/records?drafts_only=true" : kind ? `/records?kind=${kind}` : "/records", signal,
  ),
  search: (query: string, signal: AbortSignal) => request<CoachRecord[]>("/search", signal, "POST", { query } satisfies CoachSearchRequest),
  record: (id: string, signal: AbortSignal) => request<CoachRecordView>(`/records/${encodeURIComponent(id)}/version`, signal),
  save: (view: CoachRecordView, title: string, status: string, data: Record<string, unknown>, dueAt: number | null, signal: AbortSignal) =>
    request<CoachRecordView>(`/records/${encodeURIComponent(view.record.id)}`, signal, "PUT", {
      type: view.record.type, title, status, data, due_at: dueAt, expected_revision: view.revision,
    } satisfies SavedRecordUpdate),
  keep: (view: CoachRecordView, signal: AbortSignal) => request<CoachRecord>(
    `/records/${encodeURIComponent(view.record.id)}/keep`, signal, "POST", { revision: view.revision } satisfies CoachKeepRequest,
  ),
  outcome: (id: string, worked: boolean, signal: AbortSignal) =>
    request<unknown>(`/records/${encodeURIComponent(id)}/outcome`, signal, "POST", { worked } satisfies CoachOutcomeRequest),
  trash: (signal: AbortSignal) => request<CoachTrashSnapshot>("/trash", signal),
  move: (collection: "records" | "threads", id: string, signal: AbortSignal, discard = false) => request<CoachTrashItem>(
    `/${collection}/${encodeURIComponent(id)}/${discard ? "discard" : "trash"}`, signal, "POST",
  ),
  restore: (item: CoachTrashItem, signal: AbortSignal, recoveryId?: string) => request<CoachRecord | CoachThread>(
    `/trash/${item.collection}/${encodeURIComponent(item.document.id)}/restore`, signal, "POST",
    { revision: item.revision, recovery_id: recoveryId } satisfies CoachRestoreRequest,
  ),
  delete: (item: CoachTrashItem, signal: AbortSignal) => request<CoachDeleteResult>(
    `/trash/${item.collection}/${encodeURIComponent(item.document.id)}/delete`, signal, "POST",
    { revision: item.revision, confirmed: true } satisfies CoachDeleteRequest,
  ),
  empty: (digest: string, signal: AbortSignal) => request<CoachEmptyTrashResult>(
    "/trash/empty", signal, "POST", { expected_digest: digest, confirmed: true } satisfies CoachEmptyTrashRequest,
  ),
  threads: (signal: AbortSignal) => request<CoachThreadSummary[]>("/threads", signal),
  thread: async (id: string, signal: AbortSignal): Promise<CoachThreadView> => {
    const response = await coachRequest(`/journal/threads/${encodeURIComponent(id)}`, signal);
    const thread: CoachThreadView = await response.json();
    const revision = Number(response.headers.get("X-Coach-Thread-Revision"));
    return Number.isSafeInteger(revision) && revision > 0 ? { ...thread, revision } : thread;
  },
  activity: (start: string, end: string, signal: AbortSignal) =>
    request<CoachActivity[]>(`/activity?start=${start}&end=${end}`, signal),
  rhythm: (signal: AbortSignal) => request<CoachRhythm>("/rhythm", signal),
  done: (exercise: CoachExerciseDoneRequest["exercise"], signal: AbortSignal) =>
    request<CoachActivity>("/activity", signal, "POST", { exercise } satisfies CoachExerciseDoneRequest),
};

export type CoachJournalService = typeof coachJournal;

export const coachConversation = {
  status: async (signal: AbortSignal): Promise<CoachConversationStatus> => {
    const response = await coachRequest("/conversation/status", signal);
    const value: CoachConversationStatus = await response.json();
    return {
      available: value.available === true,
      reason: typeof value.reason === "string" ? value.reason : null,
      privacy: value.privacy === "own_server" ? "own_server" : "unverified",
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
      signal, "POST", { confirmation_digest: proposal.confirmation_digest } satisfies CoachConfirmationRequest)).json();
  },
};

export type CoachConversationService = typeof coachConversation;