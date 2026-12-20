import { afterEach, describe, expect, it, vi } from "vitest";
import { ownServerFailureText } from "../components/settings/OwnServerPanel";
import {
  CLIENT_STOPPED_WAITING, OwnServerRequestError, postOwnServerCheck, postOwnServerReindexCancel, postOwnServerReindexStart, postOwnServerTest,
} from "./ownServerActions";

// ADR-040 (#1452 PR 3): the own-server requests. fetch is mocked; the page's
// own wait bound is driven with fake timers, never real time.

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

describe("own server requests", () => {
  it("when the page stops waiting for Test, it says the server may still be working", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    })));
    const pending = postOwnServerTest(600).catch((reason: unknown) => reason);
    await vi.advanceTimersByTimeAsync((180 + 30) * 1000);
    const reason = await pending;
    expect(reason).toBeInstanceOf(OwnServerRequestError);
    expect((reason as OwnServerRequestError).code).toBe(CLIENT_STOPPED_WAITING);
    expect(ownServerFailureText(reason, "gpu-host")).toBe("Seraph stopped waiting; the server may still be working.");
    expect(ownServerFailureText(reason, "gpu-host")).not.toContain("Nothing was changed");
  });

  it("a request that never got an answer is not reported as the page giving up", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network"); }));
    const reason = await postOwnServerTest(10).catch((error: unknown) => error);
    expect((reason as OwnServerRequestError).code).toBeNull();
    expect(ownServerFailureText(reason, null)).toContain("Seraph's backend did not answer");
  });

  it("reads a snake_case detail as a code and a sentence as the backend's message", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "own_server_not_checked" }), { status: 409 })));
    const coded = await postOwnServerCheck(3, "http://gpu-host/v1").catch((error: unknown) => error) as OwnServerRequestError;
    expect(coded.code).toBe("own_server_not_checked");
    expect(coded.serverMessage).toBeNull();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "authenticated operator required" }), { status: 403 })));
    const plain = await postOwnServerCheck(3, "http://gpu-host/v1").catch((error: unknown) => error) as OwnServerRequestError;
    expect(plain.code).toBeNull();
    expect(plain.serverMessage).toBe("authenticated operator required");
    expect(ownServerFailureText(plain, "gpu-host")).toBe("authenticated operator required");
  });
});

// ADR-040 PR 4: Test per slot and capability, and the own-server re-index.
describe("own server slot Tests and re-index", () => {
  const bodyOf = (fetch: ReturnType<typeof vi.fn>, index = 0) => JSON.parse(String((fetch.mock.calls[index] as [string, RequestInit])[1].body));
  const urlOf = (fetch: ReturnType<typeof vi.fn>, index = 0) => String((fetch.mock.calls[index] as [string, RequestInit])[0]);

  it.each([
    ["text", undefined, { profile_id: "own_server.text", capability: "text" }],
    ["vision", undefined, { profile_id: "own_server.vision", capability: "vision" }],
    ["vision", "structured_output", { profile_id: "own_server.vision", capability: "structured_output" }],
    ["embedding", undefined, { profile_id: "own_server.embedding", capability: "embedding" }],
  ] as const)("Test for %s (%s) asks the canary for the slot's profile", async (slot, capability, expected) => {
    const fetch = vi.fn(async () => new Response(JSON.stringify({ outcome: "passed", error_code: null,
      own_server_test: { latency_ms: 9, dimension: 768 } }), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const result = await postOwnServerTest(30, slot, capability);
    expect(urlOf(fetch)).toContain("/api/settings/model-fabric/canary");
    expect(bodyOf(fetch)).toEqual({ ...expected, timeout_seconds: 30 });
    expect(result.dimension).toBe(768);
  });

  it("starts the re-index only with the destination the operator saw, and a fresh request id", async () => {
    const fetch = vi.fn(async () => new Response(JSON.stringify({ job_id: "job-1" }), { status: 202 }));
    vi.stubGlobal("fetch", fetch);
    await postOwnServerReindexStart({ revision: 8, maxItems: 500, destinationId: "own_server:2:abcdef" });
    expect(urlOf(fetch)).toContain("/api/settings/model-fabric/near-tee/embedding-reindex");
    const body = bodyOf(fetch);
    expect(body).toMatchObject({ expected_policy_revision: 8, max_items: 500, memory_egress_acknowledged: true,
      memory_egress_destination: "own_server:2:abcdef" });
    expect(typeof body.request_uuid).toBe("string");
    expect(body.request_uuid.length).toBeGreaterThan(0);
  });

  it("reports a refused re-index start with its code", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "own_server_memory_egress_destination_changed" }), { status: 409 })));
    const reason = await postOwnServerReindexStart({ revision: 8, maxItems: 5, destinationId: "d" }).catch((error: unknown) => error);
    expect((reason as OwnServerRequestError).code).toBe("own_server_memory_egress_destination_changed");
    expect(ownServerFailureText(reason, "gpu-host")).toContain("Settings → Model");
  });

  it("cancels a re-index by job id", async () => {
    const fetch = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    await postOwnServerReindexCancel("job-1");
    expect(urlOf(fetch)).toContain("/api/settings/model-fabric/near-tee/embedding-reindex/cancel");
    expect(bodyOf(fetch)).toEqual({ job_id: "job-1" });
  });
});
