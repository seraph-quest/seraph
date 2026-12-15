import { readFileSync } from "fs";
import { join } from "path";
import { fetch } from "expo/fetch";
import { ApiError, api, route } from "../api";
import type { CoachProposal } from "../contract";

jest.mock("expo/fetch", () => ({ fetch: jest.fn() }));

const origin = "https://seraph.example.ts.net";
const pair = { origin, pairing_id: `pairing-${"1".repeat(32)}`, credential: "z".repeat(43) };
const mocked = fetch as unknown as jest.Mock;

function reply(body: unknown, status = 200, headers: Record<string, string> = {}) {
  mocked.mockResolvedValueOnce({
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    headers: { get: (name: string) => headers[name.toLowerCase()] ?? null },
  });
}

function sent(index = 0): { url: string; init: { method: string; headers: Record<string, string>; body?: string } } {
  const [url, init] = mocked.mock.calls[index];
  return { url, init };
}

beforeEach(() => mocked.mockReset());

test("every request carries only the pairing, never a cookie, and refuses redirects", async () => {
  reply([]);
  await api.records(pair, "pain");
  const { url, init } = sent();
  expect(url).toBe(`${origin}/api/coach/journal/records?kind=pain`);
  expect(init).toMatchObject({ method: "GET", credentials: "omit", redirect: "error" });
  expect(init.headers).toEqual({
    "authorization": `Bearer ${pair.credential}`,
    "x-seraph-coach-pairing": pair.pairing_id,
    "accept": "application/json",
  });
  expect(init.body).toBeUndefined();
});

test("drafts are a separate listing", async () => {
  reply([]);
  await api.records(pair, undefined, true);
  expect(sent().url).toBe(`${origin}/api/coach/journal/records?drafts_only=true`);
});

test("route fills contract templates with one encoded value each", () => {
  expect(route("/api/coach/journal/records/{item_key}/keep", { item_key: "a/b" }))
    .toBe("/api/coach/journal/records/a%2Fb/keep");
  expect(route("/api/coach/journal/activity", {}, { start: "2026-12-01", end: "2026-12-14", skip: undefined }))
    .toBe("/api/coach/journal/activity?start=2026-12-01&end=2026-12-14");
  expect(() => route("/api/coach/journal/threads/{thread_id}")).toThrow("Missing thread_id");
});

test("a check-in answer posts to the shared Coach writer", async () => {
  reply({ kind: "morning", day: "2026-12-14", answered: true });
  const answer = await api.markCheckin(pair, "morning");
  expect(answer.answered).toBe(true);
  expect(sent().url).toBe(`${origin}/api/coach/journal/checkins/morning/answer`);
  expect(sent().init.method).toBe("POST");
});

test("keep sends the draft's revision as JSON", async () => {
  reply({ id: "r1", confirmed: 1 });
  await api.keep(pair, "r1", 3);
  expect(sent().init.body).toBe(JSON.stringify({ revision: 3 }));
  expect(sent().init.headers["content-type"]).toBe("application/json");
});

test.each([
  [401, "coach_phone_pairing_revoked", "no longer paired"],
  [401, "coach_phone_pairing_invalid", "no longer paired"],
  [401, "authentication_required", "no longer paired"],
  [401, "coach_phone_owner_revoked", "operator access was revoked"],
  [401, "coach_phone_sign_in_changed", "sign-in secret changed"],
  [403, "coach_phone_scope_forbidden", "not allowed from the iPhone"],
  [503, "capability_unavailable", "Coach is off"],
  [409, "coach_revision_conflict", "changed on another device"],
])("a %i %s refusal reads plainly", async (status, code, message) => {
  reply({ detail: { code } }, status);
  const failure = api.rhythm(pair);
  await expect(failure).rejects.toBeInstanceOf(ApiError);
  reply({ detail: { code } }, status);
  await expect(api.rhythm(pair)).rejects.toThrow(message);
});

test("an unreachable server asks for Tailscale", async () => {
  mocked.mockRejectedValueOnce(new TypeError("Network request failed"));
  await expect(api.threads(pair)).rejects.toThrow("Tailscale");
});

test("a thread read carries its revision header", async () => {
  reply({ id: "t1", title: "", messages: "[]", created_at: 1, updated_at: 1 }, 200, { "x-coach-thread-revision": "4" });
  const { revision } = await api.thread(pair, "t1");
  expect(revision).toBe(4);
});

test("a turn reply must answer exactly the sent message", async () => {
  const request = { thread_id: "t1", message_id: "m1", expected_revision: 2, text: "Hello" };
  reply({ thread_id: "t1", message_id: "m1", revision: 3, mode: "auto", reply: "Hi" });
  await expect(api.turn(pair, request)).resolves.toMatchObject({ reply: "Hi" });
  expect(JSON.parse(sent().init.body!)).toEqual(request);
  reply({ thread_id: "t1", message_id: "m1", revision: 9, mode: "auto", reply: "Hi" });
  await expect(api.turn(pair, request)).rejects.toThrow("unexpected reply");
});

/**
 * The server's phone scope (`COACH_PHONE_ROUTES` in backend/src/auth/coach_phone.py)
 * and what this app calls must be the same set: an app request outside it
 * would be refused, and a server grant the app never uses is needless scope.
 */
test("the app calls exactly the routes a phone pairing is allowed", async () => {
  const source = readFileSync(join(__dirname, "../../../backend/src/auth/coach_phone.py"), "utf8");
  const block = /COACH_PHONE_ROUTES[^=]*= \(([\s\S]*?)\n\)/.exec(source)?.[1] ?? "";
  const allowed = [...block.matchAll(/\("(GET|POST|PUT)", "([^"]+)"\)/g)].map(([, method, path]) => ({ method, path }));
  expect(allowed.length).toBeGreaterThan(10);
  const pattern = (path: string) => new RegExp(`^${path.replace(/\{kind\}/g, "(morning|evening)").replace(/\{[a-z_]+\}/g, "[^/?]+")}$`);

  mocked.mockImplementation(async () => ({
    ok: true, status: 200, headers: { get: () => null },
    json: async () => ({ thread_id: "t1", message_id: "m1", revision: 1, mode: "auto", reply: "" }),
  }));
  const proposal = { proposal_id: "p1", confirmation_digest: "a".repeat(64) } as CoachProposal;
  await Promise.all([
    api.status(pair), api.records(pair), api.records(pair, "win"), api.records(pair, undefined, true),
    api.search(pair, "train"), api.keep(pair, "r1", 1), api.discard(pair, "r1"),
    api.activity(pair, "2026-12-01", "2026-12-14"), api.markExercise(pair, "quiet_room"), api.rhythm(pair),
    api.focus(pair), api.checkin(pair, "morning"), api.checkin(pair, "evening"),
    api.markCheckin(pair, "morning"), api.markCheckin(pair, "evening"), api.threads(pair), api.thread(pair, "t1"),
    api.turn(pair, { thread_id: "t1", message_id: "m1", expected_revision: 0, text: "Hi" }), api.confirm(pair, proposal),
  ]);
  const used = new Set<string>();
  for (const [url, init] of mocked.mock.calls as Array<[string, { method: string }]>) {
    const { pathname } = new URL(url);
    const match = allowed.find(item => item.method === init.method && pattern(item.path).test(pathname));
    expect(match).toBeDefined();
    used.add(`${match!.method} ${match!.path}`);
  }
  expect([...used].sort()).toEqual(allowed.map(item => `${item.method} ${item.path}`).sort());
});
