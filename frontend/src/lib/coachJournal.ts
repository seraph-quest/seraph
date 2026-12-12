import { API_URL } from "../config/constants";
import { apiFetch } from "./api";

export const COACH_KINDS = {
  pain: "Pains",
  issue: "Issues",
  principle: "Principles",
  decision: "Decisions",
  self_image: "Self-images",
  win: "Wins",
} as const;

export type CoachKind = keyof typeof COACH_KINDS;
export type CoachRecord = {
  id: string;
  type: CoachKind | "goal";
  title: string;
  status: string;
  data: string;
  confirmed: 0 | 1;
  thread_id: string | null;
  due_at: number | null;
  created_at: number;
  updated_at: number;
};
export type CoachRecordView = { record: CoachRecord; revision: number };
export type CoachThreadSummary = { id: string; title: string; about_record: string | null };
export type CoachThread = CoachThreadSummary & { messages: string; revision?: number };
export type CoachTrashCollection = "records" | "threads" | "goal_import_links";
export type CoachTrashItem = {
  collection: CoachTrashCollection;
  document: CoachThread | CoachRecord;
  deleted_at: number;
  revision: number;
};
export type CoachTrashSnapshot = { items: CoachTrashItem[]; total: number; confirmation_digest: string };
export type CoachActivity = { exercise: string; day: string; record_id: string | null };
export type CoachRhythm = {
  rules: Record<string, { per: "day" | "week" | "off"; times: number | null }>;
  rest_days: number[];
  started: string | null;
  since: Record<string, string>;
};

export class CoachRequestError extends Error {
  constructor(readonly status: number, readonly code: string) {
    super(code);
  }
}

export async function coachRequest(path: string, signal: AbortSignal, method = "GET", body?: unknown): Promise<Response> {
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

async function request<T>(path: string, signal: AbortSignal, method = "GET", body?: unknown): Promise<T> {
  const response = await coachRequest(`/journal${path}`, signal, method, body);
  return response.json();
}

export const coachJournal = {
  logPain: (text: string, intensity: number, dueAt: number, signal: AbortSignal) => request<CoachRecordView>(
    "/records", signal, "POST", { type: "pain", title: text, status: "unreflected", due_at: dueAt, data: { intensity } },
  ),
  records: (signal: AbortSignal, kind?: CoachKind, drafts = false) => request<CoachRecordView[]>(
    drafts ? "/records?drafts_only=true" : kind ? `/records?kind=${kind}` : "/records", signal,
  ),
  search: (query: string, signal: AbortSignal) => request<CoachRecord[]>("/search", signal, "POST", { query }),
  record: (id: string, signal: AbortSignal) => request<CoachRecordView>(`/records/${encodeURIComponent(id)}/version`, signal),
  save: (view: CoachRecordView, title: string, status: string, data: Record<string, unknown>, dueAt: number | null, signal: AbortSignal) =>
    request<CoachRecordView>(`/records/${encodeURIComponent(view.record.id)}`, signal, "PUT", {
      type: view.record.type, title, status, data, due_at: dueAt, expected_revision: view.revision,
    }),
  keep: (view: CoachRecordView, signal: AbortSignal) => request<CoachRecord>(
    `/records/${encodeURIComponent(view.record.id)}/keep`, signal, "POST", { revision: view.revision },
  ),
  outcome: (id: string, worked: boolean, signal: AbortSignal) =>
    request<unknown>(`/records/${encodeURIComponent(id)}/outcome`, signal, "POST", { worked }),
  trash: (signal: AbortSignal) => request<CoachTrashSnapshot>("/trash", signal),
  move: (collection: "records" | "threads", id: string, signal: AbortSignal, discard = false) => request<CoachTrashItem>(
    `/${collection}/${encodeURIComponent(id)}/${discard ? "discard" : "trash"}`, signal, "POST",
  ),
  restore: (item: CoachTrashItem, signal: AbortSignal, recoveryId?: string) => request<CoachThread | CoachRecord>(
    `/trash/${item.collection}/${encodeURIComponent(item.document.id)}/restore`, signal, "POST", { revision: item.revision, recovery_id: recoveryId },
  ),
  delete: (item: CoachTrashItem, signal: AbortSignal) => request<{ deleted: boolean }>(
    `/trash/${item.collection}/${encodeURIComponent(item.document.id)}/delete`, signal, "POST",
    { revision: item.revision, confirmed: true },
  ),
  empty: (digest: string, signal: AbortSignal) => request<{ deleted_count: number }>(
    "/trash/empty", signal, "POST", { expected_digest: digest, confirmed: true },
  ),
  threads: (signal: AbortSignal) => request<CoachThreadSummary[]>("/threads", signal),
  thread: async (id: string, signal: AbortSignal): Promise<CoachThread> => {
    const response = await coachRequest(`/journal/threads/${encodeURIComponent(id)}`, signal);
    const thread: CoachThread = await response.json();
    const revision = Number(response.headers.get("X-Coach-Thread-Revision"));
    return Number.isSafeInteger(revision) && revision > 0 ? { ...thread, revision } : thread;
  },
  activity: (start: string, end: string, signal: AbortSignal) =>
    request<CoachActivity[]>(`/activity?start=${start}&end=${end}`, signal),
  rhythm: (signal: AbortSignal) => request<CoachRhythm>("/rhythm", signal),
  done: (exercise: string, signal: AbortSignal) =>
    request<CoachActivity>("/activity", signal, "POST", { exercise }),
};

export type CoachJournalService = typeof coachJournal;

export function isCoachActive(runtime: unknown): boolean {
  const status = runtime as { seams?: unknown };
  return Array.isArray(status?.seams) && status.seams.some((value: unknown) => {
    if (!value || typeof value !== "object") return false;
    const seam = value as Record<string, unknown>;
    return seam.domain === "seraph.coach.v1" && seam.state === "active" && seam.owner_kind === "cordis";
  });
}
