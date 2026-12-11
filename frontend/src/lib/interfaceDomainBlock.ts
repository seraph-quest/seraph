/**
 * Typed interface-domain blocks (#1208, design #1026 D4).
 *
 * When a cockpit route's interface domain (settings, HTTP or WebSocket) is not
 * active, the backend answers the shared typed 503
 * `{detail: {code, automatic_retry, recovery_action, domain, state, recovery}}`
 * instead of unmounting the route. `apiFetch` reads that body and announces it
 * with `INTERFACE_DOMAIN_BLOCKED_EVENT`; the cockpit banner renders it. Only
 * the closed set of interface domains and bounded strings pass; anything else
 * (including the state gate's own 503, which names no domain) is not a block.
 */
export const INTERFACE_DOMAINS = ["seraph.settings.v1", "seraph.http.v1", "seraph.websocket.v1"] as const;
export type InterfaceDomain = (typeof INTERFACE_DOMAINS)[number];
export const INTERFACE_DOMAIN_BLOCKED_EVENT = "seraph:interface-domain-blocked";
/**
 * The operator asks a blocked interface to be tried again (#1352). A blocked
 * WebSocket close (1013 `interface_blocked`, `automatic_retry: false`) never
 * schedules a reconnect on its own; this event, sent by the banner's
 * Reconnect action, opens exactly one new connection.
 */
export const INTERFACE_DOMAIN_RETRY_EVENT = "seraph:interface-domain-retry";

export interface InterfaceDomainBlock {
  domain: InterfaceDomain;
  state: string;
  reason: string;
  recoveryAction: string | null;
  recovery: string | null;
}

const CODE = /^[A-Za-z0-9_.:-]{1,96}$/;
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const bounded = (value: unknown, max: number): string | null =>
  typeof value === "string" && value.length > 0 && value.length <= max ? value : null;

/** The typed block in a response body, or `null` when the body is not one. */
export function parseInterfaceDomainBlock(status: number, body: unknown): InterfaceDomainBlock | null {
  if (status !== 503 || !record(body) || !record(body.detail)) return null;
  const detail = body.detail;
  const domain = detail.domain;
  if (typeof domain !== "string" || !(INTERFACE_DOMAINS as readonly string[]).includes(domain)) return null;
  const reason = bounded(detail.code, 96);
  const state = bounded(detail.state, 32);
  if (!reason || !CODE.test(reason) || !state || !CODE.test(state) || detail.automatic_retry !== false) return null;
  const action = bounded(detail.recovery_action, 96);
  return {
    domain: domain as InterfaceDomain,
    state,
    reason,
    recoveryAction: action && CODE.test(action) ? action : null,
    recovery: bounded(detail.recovery, 600),
  };
}

/** Read a 503 response (from a clone) and announce a typed interface block, if it is one. */
export async function announceInterfaceDomainBlock(response: Response): Promise<InterfaceDomainBlock | null> {
  if (response.status !== 503 || typeof window === "undefined") return null;
  let body: unknown;
  try {
    body = await response.clone().json();
  } catch {
    return null;
  }
  const block = parseInterfaceDomainBlock(response.status, body);
  if (block) window.dispatchEvent(new CustomEvent<InterfaceDomainBlock>(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block }));
  return block;
}

/**
 * Whether this block means the whole backend booted management-only (#1210):
 * its Cordis runtime is missing, so only a restart with it ends the block.
 */
export function isManagementOnlyBlock(block: InterfaceDomainBlock): boolean {
  return block.reason.startsWith("management_only_");
}

/**
 * Whether this block means chat is off because the Cordis runtime is not
 * available: a management-only boot (#1210), or a Cordis-owned interface whose
 * child does not prove its plugin.
 */
export function isCordisUnavailableBlock(block: InterfaceDomainBlock): boolean {
  return isManagementOnlyBlock(block) || block.recoveryAction === "start_cordis_or_roll_back";
}

/** One plain sentence for a chat message refused because Cordis is not available; the fix is in Settings. */
export function cordisUnavailableChatText(block: InterfaceDomainBlock): string {
  const cause = block.reason.replace(/^management_only_/, "");
  return `Chat is off because Seraph's Cordis runtime is not available (${cause}); Open Settings shows the fix.`;
}

/** Operator-facing label for one block. */
export function interfaceDomainBlockLabel(block: InterfaceDomainBlock): string {
  const name = block.domain === "seraph.settings.v1" ? "Settings" : block.domain === "seraph.http.v1" ? "Cockpit API" : "Live chat connection";
  return `${name} unavailable: ${block.state} · ${block.reason}`;
}

/** The WebSocket close the backend sends for a blocked interface: accepted, then 1013 `interface_blocked`. */
export const WEBSOCKET_BLOCKED_CODE = 1013;
export const WEBSOCKET_BLOCKED_REASON = "interface_blocked";

/**
 * The block a WebSocket close stands for, or `null`. The handshake is not
 * authenticated when the gate closes it, so the backend names no reason; the
 * operator finds it in Settings → Diagnostics → Runtime host.
 */
export function websocketCloseBlock(code: number, reason: string): InterfaceDomainBlock | null {
  if (code !== WEBSOCKET_BLOCKED_CODE || reason !== WEBSOCKET_BLOCKED_REASON) return null;
  return {
    domain: "seraph.websocket.v1", state: "blocked", reason: WEBSOCKET_BLOCKED_REASON, recoveryAction: null,
    recovery: "Open Settings → Diagnostics → Runtime host to see why. Before the legacy owner retirement you can roll the interfaces back to legacy there; after it, restart Seraph.",
  };
}

/** Announce a blocked-interface WebSocket close to the banner; returns whether it was one. */
export function announceWebSocketClose(code: number, reason: string): boolean {
  const block = websocketCloseBlock(code, reason);
  if (block && typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent<InterfaceDomainBlock>(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block }));
  }
  return block !== null;
}

/** Ask for one new attempt at a blocked interface (the banner's Reconnect action). */
export function requestInterfaceDomainRetry(domain: InterfaceDomain): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent<InterfaceDomain>(INTERFACE_DOMAIN_RETRY_EVENT, { detail: domain }));
}
