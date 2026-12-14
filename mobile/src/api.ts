import { fetch } from "expo/fetch";
import { coachURL, type Pairing } from "./connection";
import type {
  ApiPath, CheckinKind, CoachProposal, KeepBody, Method, Ok, Query, RecordKind, TurnRequest,
} from "./contract";

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

export function readable(error: unknown): string {
  return error instanceof ApiError ? error.message : "Something went wrong. Try again.";
}

type QueryValue = string | number | boolean | null | undefined;

/**
 * A request path from a route template of the generated contract. Only
 * templates the backend actually declares compile; each `{name}` is filled
 * with one encoded value.
 */
export function route<P extends ApiPath>(
  template: P, params: Record<string, string> = {}, query: Record<string, QueryValue> = {},
): string {
  const path = template.replace(/\{([a-z_]+)\}/g, (_match, name: string) => {
    const value = params[name];
    if (value === undefined || value === "") throw new Error(`Missing ${name}.`);
    return encodeURIComponent(value);
  });
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== null && value !== undefined) search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `${path}?${text}` : path;
}

function failure(status: number, code: string | undefined): ApiError {
  // A pairing is independent of any browser login: signing out of Seraph on the
  // computer never ends it. It ends only when it is revoked in the Devices list,
  // the operator's access is revoked, the sign-in secret changes, or a workspace
  // restore invalidates its credential.
  if (code === "coach_phone_owner_revoked") {
    return new ApiError(
      "Your Seraph operator access was revoked, which ended this iPhone's pairing. " +
      "Sign in to Seraph, then pair this iPhone again.", 401);
  }
  if (code === "coach_phone_sign_in_changed") {
    return new ApiError(
      "The Seraph sign-in secret changed, which ended this iPhone's pairing. " +
      "Pair this iPhone again from Seraph Settings.", 401);
  }
  if (status === 401) {
    return new ApiError("This iPhone is no longer paired. Create a new code in Seraph Settings.", 401);
  }
  if (status === 403) return new ApiError("This request is not allowed from the iPhone. Check your Tailscale connection.", 403);
  if (status === 503) return new ApiError("Coach is off or temporarily unavailable in Seraph.", 503);
  if (status === 409) return new ApiError("This item changed on another device. Reopen it before trying again.", 409);
  if (status === 404) return new ApiError("This item is unavailable.", 404);
  return new ApiError(`Seraph could not complete the request (${status}).`, status);
}

async function call<P extends ApiPath, M extends Method>(
  pair: Pairing,
  method: M,
  template: P,
  { params, query, data }: { params?: Record<string, string>; query?: Query<P, M>; data?: unknown } = {},
): Promise<{ data: Ok<P, M>; headers: Headers }> {
  const url = coachURL(pair, route(template, params, (query ?? {}) as unknown as Record<string, QueryValue>));
  const signal = new AbortController();
  const timer = setTimeout(() => signal.abort(), 15_000);
  try {
    // Expo's native fetch denies redirects in its URLSession delegate. The
    // React Native global fetch does not supply that transport contract.
    const response = await fetch(url, {
      method: method.toUpperCase(),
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
      throw failure(response.status, problem?.detail?.code);
    }
    return { data: await response.json() as Ok<P, M>, headers: response.headers };
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError("Could not reach Seraph. Check that Tailscale is on, then try again.", 0);
  } finally {
    clearTimeout(timer);
  }
}

const read = async <P extends ApiPath>(pair: Pairing, template: P, params?: Record<string, string>, query?: Query<P, "get">) =>
  (await call(pair, "get", template, { params, query })).data;
const post = async <P extends ApiPath>(pair: Pairing, template: P, params?: Record<string, string>, data?: unknown) =>
  (await call(pair, "post", template, { params, data })).data;

export const api = {
  status: (pair: Pairing) => read(pair, "/api/coach/conversation/status"),
  records: (pair: Pairing, kind?: RecordKind, drafts = false) =>
    read(pair, "/api/coach/journal/records", undefined, drafts ? { drafts_only: true } : { kind }),
  // CONTRACT GAP (#1519): the search body is not declared in the OpenAPI export yet.
  search: (pair: Pairing, query: string) => post(pair, "/api/coach/journal/search", undefined, { query }),
  keep: (pair: Pairing, id: string, revision: number) =>
    post(pair, "/api/coach/journal/records/{item_key}/keep", { item_key: id }, { revision } satisfies KeepBody),
  discard: (pair: Pairing, id: string) => post(pair, "/api/coach/journal/records/{item_key}/discard", { item_key: id }),
  activity: (pair: Pairing, start: string, end: string) =>
    read(pair, "/api/coach/journal/activity", undefined, { start, end }),
  // CONTRACT GAP (#1519): the exercise body is not declared in the OpenAPI export yet.
  markExercise: (pair: Pairing, exercise: string) => post(pair, "/api/coach/journal/activity", undefined, { exercise }),
  rhythm: (pair: Pairing) => read(pair, "/api/coach/journal/rhythm"),
  focus: (pair: Pairing) => read(pair, "/api/coach/journal/checkins/morning/focus"),
  checkin: (pair: Pairing, kind: CheckinKind) => read(pair, "/api/coach/journal/checkins/{kind}/answer", { kind }),
  markCheckin: (pair: Pairing, kind: CheckinKind) => post(pair, "/api/coach/journal/checkins/{kind}/answer", { kind }),
  threads: (pair: Pairing) => read(pair, "/api/coach/journal/threads"),
  thread: async (pair: Pairing, id: string) => {
    const { data, headers } = await call(pair, "get", "/api/coach/journal/threads/{thread_id}", { params: { thread_id: id } });
    // The revision travels in a response header the OpenAPI export does not model.
    const value = headers.get("x-coach-thread-revision");
    const revision = value && /^\d+$/.test(value) ? Number(value) : null;
    return { data, revision };
  },
  turn: async (pair: Pairing, request: TurnRequest) => {
    const result = await post(pair, "/api/coach/conversation/turns", undefined, request);
    if (result.thread_id !== request.thread_id || result.message_id !== request.message_id ||
        result.revision !== request.expected_revision + 1 || typeof result.reply !== "string") {
      throw new ApiError("Coach returned an unexpected reply. Reopen the conversation.", 0);
    }
    return result;
  },
  confirm: (pair: Pairing, proposal: CoachProposal) => post(
    pair, "/api/coach/conversation/proposals/{proposal_id}/confirm", { proposal_id: proposal.proposal_id },
    { confirmation_digest: proposal.confirmation_digest } satisfies Pick<CoachProposal, "confirmation_digest">,
  ),
};
