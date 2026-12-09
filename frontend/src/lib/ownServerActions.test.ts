import { afterEach, describe, expect, it, vi } from "vitest";
import { ownServerFailureText } from "../components/settings/OwnServerPanel";
import { CLIENT_STOPPED_WAITING, OwnServerRequestError, postOwnServerCheck, postOwnServerTest } from "./ownServerActions";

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
