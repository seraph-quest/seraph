import { fetch } from "expo/fetch";
import { coachURL, type Pairing } from "./connection";
import type {
  Activity, CheckinKind, CoachProposal, CoachReply, RecordItem, RecordKind, RecordView, Rhythm,
  ThreadDetail, ThreadSummary,
} from "./types";

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export function readable(error: unknown): string {
  return error instanceof ApiError ? error.message : "Something went wrong. Try again.";
}

async function request<T>(
  pair: Pairing,
  path: string,
  { method = "GET", data }: { method?: "GET" | "POST" | "PUT"; data?: unknown } = {},
): Promise<{ data: T; headers: Headers }> {
  const url = coachURL(pair, path);
  const signal = new AbortController();
  const timer = setTimeout(() => signal.abort(), 15_000);
  try {
    // Expo's native fetch denies redirects in its URLSession delegate. The
    // React Native global fetch does not supply that transport contract.
    const response = await fetch(url, {
      method,
      signal: signal.signal,
      credentials: "omit",
      redirect: "error",
      headers: {
        "authorization": `Bearer ${pair.credential}`,
        "x-seraph-coach-pairing": pair.pairing_id,
        "accept": "application/json",
        ...(data === undefined ? {} : { "content-type": "application/json" }),
      },
      body: data === undefined ? undefined : JSON.stringify(data),
    });
    if (!response.ok) {
      const problem = await response.json().catch(() => null) as { detail?: { code?: string } } | null;
      const code = problem?.detail?.code;
      if (code === "coach_phone_pairing_revoked" || code === "session_revoked" || response.status === 401) {
        throw new ApiError("This iPhone is no longer paired. Create a new code in Seraph Settings.", 401);
      }
      if (response.status === 403) throw new ApiError("This request is not allowed from the iPhone. Check your Tailscale connection.", 403);
      if (response.status === 503) throw new ApiError("Coach is offline or temporarily unavailable in Seraph.", 503);
      if (response.status === 409) throw new ApiError("This item changed on another device. Reopen it before trying again.", 409);
      if (response.status === 404) throw new ApiError("This item is unavailable.", 404);
      throw new ApiError(`Seraph could not complete the request (${response.status}).`, response.status);
    }
    return { data: await response.json() as T, headers: response.headers };
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError("Could not reach Seraph. Check that Tailscale is on, then try again.", 0);
  } finally {
    clearTimeout(timer);
  }
}

const journal = "/api/coach/journal";
const part = encodeURIComponent;
const read = async <T>(pair: Pairing, path: string) => (await request<T>(pair, path)).data;
const post = async <T>(pair: Pairing, path: string, data?: unknown) =>
  (await request<T>(pair, path, { method: "POST", data })).data;

export const api = {
  records: (pair: Pairing, kind?: RecordKind) =>
    read<RecordView[]>(pair, `${journal}/records${kind ? `?kind=${part(kind)}` : ""}`),
  search: (pair: Pairing, query: string) =>
    post<RecordItem[]>(pair, `${journal}/search`, { query }),
  keep: (pair: Pairing, id: string, revision: number) =>
    post<RecordItem>(pair, `${journal}/records/${part(id)}/keep`, { revision }),
  discard: (pair: Pairing, id: string) => post(pair, `${journal}/records/${part(id)}/discard`),
  activity: (pair: Pairing, start: string, end: string) =>
    read<Activity[]>(pair, `${journal}/activity?start=${part(start)}&end=${part(end)}`),
  markExercise: (pair: Pairing, exercise: string) => post<Activity>(pair, `${journal}/activity`, { exercise }),
  rhythm: (pair: Pairing) => read<Rhythm>(pair, `${journal}/rhythm`),
  checkin: (pair: Pairing, kind: CheckinKind) =>
    read<{ day: string; answered: boolean }>(pair, `${journal}/checkins/${kind}/answer`),
  markCheckin: (pair: Pairing, kind: CheckinKind) =>
    post<{ day: string; answered: boolean }>(pair, `${journal}/checkins/${kind}/answer`),
  threads: (pair: Pairing) => read<ThreadSummary[]>(pair, `${journal}/threads`),
  thread: async (pair: Pairing, id: string) => {
    const { data, headers } = await request<ThreadDetail>(pair, `${journal}/threads/${part(id)}`);
    const value = headers.get("x-coach-thread-revision");
    const revision = value && /^\d+$/.test(value) ? Number(value) : null;
    return { data, revision };
  },
  turn: (pair: Pairing, thread_id: string, message_id: string, expected_revision: number, text: string) =>
    post<CoachReply>(pair, "/api/coach/conversation/turns", { thread_id, message_id, expected_revision, text }),
  confirm: (pair: Pairing, proposal: CoachProposal) => post<RecordView>(
    pair, `/api/coach/conversation/proposals/${part(proposal.proposal_id)}/confirm`,
    { confirmation_digest: proposal.confirmation_digest },
  ),
};
