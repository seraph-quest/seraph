export interface Pairing {
  origin: string;
  pairing_id: string;
  credential: string;
}

/** Never forward a credential to alternate domains, ports, paths, or HTTP. */
export function tailnetOrigin(value: string): string {
  const clean = value.trim().replace(/\/$/, "");
  if (!/^https:\/\/[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+\.ts\.net$/i.test(clean)) {
    throw new Error("Enter your Seraph Tailscale HTTPS address, ending in .ts.net.");
  }
  return clean.toLowerCase();
}

export function parsePairing(value: string): Pairing {
  let candidate: unknown;
  try {
    candidate = JSON.parse(value);
  } catch {
    throw new Error("Paste the pairing code from Seraph Settings.");
  }
  if (!candidate || typeof candidate !== "object" || !("origin" in candidate) ||
      !("pairing_id" in candidate) || !("credential" in candidate) ||
      typeof candidate.origin !== "string" || typeof candidate.pairing_id !== "string" ||
      !/^pairing-[0-9a-f]{32}$/.test(candidate.pairing_id) || typeof candidate.credential !== "string" ||
      !/^[A-Za-z0-9_-]{43}$/.test(candidate.credential)) {
    throw new Error("This pairing code is invalid. Create a new code in Seraph Settings.");
  }
  return {
    origin: tailnetOrigin(candidate.origin),
    pairing_id: candidate.pairing_id,
    credential: candidate.credential,
  };
}

export function coachURL(pairing: Pairing, path: string): string {
  if (!path.startsWith("/api/coach/") || /[\\#\r\n]/.test(path) || path.split(/[/?]/).some(part => part === ".." || part === ".")) {
    throw new Error("This request is outside Coach.");
  }
  const origin = tailnetOrigin(pairing.origin);
  const target = new URL(path, origin);
  if (target.origin !== origin || !target.pathname.startsWith("/api/coach/")) {
    throw new Error("This request is outside Coach.");
  }
  return target.href;
}

const SERAPH_WS_PATHS = new Set(["/ws/chat", "/ws/voice"]);

function isAllowedSeraphHttpPath(path: string): boolean {
  return (
    path.startsWith("/api/coach/")
    || path.startsWith("/api/voice/")
    || path === "/api/sessions"
    || path.startsWith("/api/sessions/")
    || path.startsWith("/api/sessions?")
  );
}

export function seraphURL(pairing: Pairing, path: string): string {
  if (
    !isAllowedSeraphHttpPath(path)
    || /[\\#\r\n]/.test(path)
    || path.split(/[/?]/).some(part => part === ".." || part === ".")
  ) {
    throw new Error("This request is outside allowed Seraph mobile routes.");
  }
  const origin = tailnetOrigin(pairing.origin);
  const target = new URL(path, origin);
  if (target.origin !== origin || !isAllowedSeraphHttpPath(target.pathname)) {
    throw new Error("This request is outside allowed Seraph mobile routes.");
  }
  return target.href;
}

export function seraphWebSocketURL(pairing: Pairing, path: string): string {
  if (!SERAPH_WS_PATHS.has(path)) {
    throw new Error("This WebSocket route is outside allowed Seraph mobile routes.");
  }
  const origin = tailnetOrigin(pairing.origin);
  const target = new URL(path, origin);
  if (target.origin !== origin || !SERAPH_WS_PATHS.has(target.pathname)) {
    throw new Error("This WebSocket route is outside allowed Seraph mobile routes.");
  }
  return `wss://${target.host}${target.pathname}`;
}
