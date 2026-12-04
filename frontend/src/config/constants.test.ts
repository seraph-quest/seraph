import { describe, it, expect } from "vitest";
import { TOOL_NAMES, POSITIONS, resolveApiUrl, resolveWsUrl } from "./constants";

describe("TOOL_NAMES", () => {
  it("has expected count of native tools", () => {
    const count = Object.keys(TOOL_NAMES).length;
    // 12 native tools (MCP tools loaded dynamically from API)
    expect(count).toBeGreaterThanOrEqual(12);
  });
});

describe("POSITIONS", () => {
  it("all values are in 0-100 range", () => {
    for (const [, value] of Object.entries(POSITIONS)) {
      expect(value).toBeGreaterThanOrEqual(0);
      expect(value).toBeLessThanOrEqual(100);
    }
  });
});

describe("resolveWsUrl / resolveApiUrl (#1138)", () => {
  const page = (protocol: string, hostname: string, port = "") => ({
    protocol,
    hostname,
    host: port ? `${hostname}:${port}` : hostname,
  });

  it("uses same-origin wss and API on an https loopback page", () => {
    expect(resolveWsUrl(page("https:", "localhost"))).toBe("wss://localhost/ws/chat");
    expect(resolveApiUrl(page("https:", "localhost"))).toBe("");
    expect(resolveWsUrl(page("https:", "127.0.0.1", "8443"))).toBe("wss://127.0.0.1:8443/ws/chat");
  });

  it("uses same-origin wss and API on a remote https origin", () => {
    expect(resolveWsUrl(page("https:", "seraph.test"))).toBe("wss://seraph.test/ws/chat");
    expect(resolveApiUrl(page("https:", "seraph.test"))).toBe("");
  });

  it("keeps the dev-stack backend port for plain-http loopback pages", () => {
    expect(resolveWsUrl(page("http:", "127.0.0.1", "3001"))).toBe("ws://127.0.0.1:8004/ws/chat");
    expect(resolveApiUrl(page("http:", "127.0.0.1", "3001"))).toBe("http://127.0.0.1:8004");
    expect(resolveWsUrl(page("http:", "localhost", "3001"))).toBe("ws://localhost:8004/ws/chat");
  });

  it("falls back to the dev backend without a window", () => {
    expect(resolveWsUrl(undefined)).toBe("ws://localhost:8004/ws/chat");
    expect(resolveApiUrl(undefined)).toBe("http://localhost:8004");
  });
});
