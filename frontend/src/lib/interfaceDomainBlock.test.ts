import { afterEach, expect, it, vi } from "vitest";
import { apiFetch } from "./api";
import { INTERFACE_DOMAIN_BLOCKED_EVENT, parseInterfaceDomainBlock, type InterfaceDomainBlock } from "./interfaceDomainBlock";

// The exact body the backend's shared typed 503 sends for a blocked interface (#1208).
const blockedBody = { detail: {
  code: "cordis_boot_proof_missing", automatic_retry: false, recovery_action: "start_cordis_or_roll_back",
  domain: "seraph.http.v1", state: "blocked", recovery: "Start the Cordis runtime, or roll the domain back." } };

afterEach(() => { vi.unstubAllGlobals(); });

it("parses the typed interface block and nothing else", () => {
  expect(parseInterfaceDomainBlock(503, blockedBody)).toEqual({
    domain: "seraph.http.v1", state: "blocked", reason: "cordis_boot_proof_missing",
    recoveryAction: "start_cordis_or_roll_back", recovery: "Start the Cordis runtime, or roll the domain back." });
  // The state gate's own 503 names no domain: not an interface block.
  expect(parseInterfaceDomainBlock(503, { detail: { code: "state_provider_maintenance", automatic_retry: false,
    recovery_action: "retry_after_maintenance" } })).toBeNull();
  expect(parseInterfaceDomainBlock(200, blockedBody)).toBeNull();
  expect(parseInterfaceDomainBlock(503, { detail: { ...blockedBody.detail, domain: "seraph.memory.v1" } })).toBeNull();
  expect(parseInterfaceDomainBlock(503, { detail: { ...blockedBody.detail, code: "<script>" } })).toBeNull();
  expect(parseInterfaceDomainBlock(503, { detail: { ...blockedBody.detail, automatic_retry: true } })).toBeNull();
  expect(parseInterfaceDomainBlock(503, "not json")).toBeNull();
});

it("apiFetch announces a typed block and still returns the response to its caller", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(blockedBody), {
    status: 503, headers: { "content-type": "application/json" } })));
  const seen: InterfaceDomainBlock[] = [];
  const listener = (event: Event) => seen.push((event as CustomEvent<InterfaceDomainBlock>).detail);
  window.addEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, listener);
  try {
    const response = await apiFetch("/api/tools");
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual(blockedBody);
  } finally { window.removeEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, listener); }
  expect(seen.map(block => [block.domain, block.reason])).toEqual([["seraph.http.v1", "cordis_boot_proof_missing"]]);
});

it("turns only the blocked-interface WebSocket close into a banner block", async () => {
  const { announceWebSocketClose, websocketCloseBlock } = await import("./interfaceDomainBlock");
  expect(websocketCloseBlock(1013, "interface_blocked")).toMatchObject({ domain: "seraph.websocket.v1", state: "blocked", reason: "interface_blocked" });
  // auth_storage_busy also uses 1013; an auth close and a normal close are not interface blocks.
  expect(websocketCloseBlock(1013, "auth_storage_busy")).toBeNull();
  expect(websocketCloseBlock(4401, "interface_blocked")).toBeNull();
  expect(websocketCloseBlock(1000, "")).toBeNull();
  const seen: InterfaceDomainBlock[] = [];
  const listener = (event: Event) => seen.push((event as CustomEvent<InterfaceDomainBlock>).detail);
  window.addEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, listener);
  try {
    expect(announceWebSocketClose(1013, "interface_blocked")).toBe(true);
    expect(announceWebSocketClose(1013, "auth_storage_busy")).toBe(false);
  } finally { window.removeEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, listener); }
  expect(seen.map(block => block.domain)).toEqual(["seraph.websocket.v1"]);
});
