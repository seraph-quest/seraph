// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  McpCardState,
  ThemeMode,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import { ConnectorsTab } from "./ConnectorsTab";

afterEach(cleanup);

function makeBridge(overrides: Partial<SeraphHostBridge> = {}): SeraphHostBridge {
  const snapshot: ChatSnapshot = {
    messages: [],
    sessions: [],
    sessionId: "sess-1",
    connected: true,
    busy: false,
    runtimeStatus: { ready: true, label: "Ready" },
    theme: ThemeMode.Night,
    speakEnabled: false,
    voiceState: CompanionState.Idle,
    voiceRms: 0,
    partialTranscript: "",
    voiceError: null,
    ttsWarning: null,
    hudVisible: false,
    vpnStatus: null,
  };
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch: vi.fn(async () => new Response(JSON.stringify({}), { status: 200 })),
    getSnapshot: () => snapshot,
    subscribe: () => () => {},
    sendMessage: vi.fn(async () => {}),
    selectSession: vi.fn(async () => {}),
    newSession: vi.fn(),
    refreshRuntimeStatus: vi.fn(async () => {}),
    setTheme: vi.fn(),
    startVoiceInput: vi.fn(async () => {}),
    stopVoiceInput: vi.fn(async () => {}),
    bargeIn: vi.fn(async () => {}),
    setSpeakEnabled: vi.fn(async () => {}),
    ...overrides,
  };
}

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("ConnectorsTab", () => {
  it("loads all 7 connector surfaces, executes exact mutation payloads, and manages MCP cards", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });

      if (path === "/api/connectors" && method === "GET") {
        return jsonResp({
          connectors: [
            {
              connector_id: "gmail",
              display_name: "Gmail",
              enabled: true,
              runtime: true,
              available: true,
              connections: [
                {
                  connection_id: "rc-1",
                  connector_id: "gmail",
                  state: "ready",
                  revision: 4,
                  account_label: "alice@example.com",
                  grants: [{ grant_id: "rg-1", capability_id: "mail.read", state: "active", revision: 2 }],
                },
                {
                  connection_id: "rc-revoked",
                  connector_id: "gmail",
                  state: "revoked",
                  revision: 5,
                  account_label: "old@example.com",
                  grants: [],
                },
              ],
            },
          ],
        });
      }
      if (path === "/api/connectors/mcp" && method === "GET") {
        return jsonResp({
          cards: [
            {
              server: "notes-mcp",
              connector_id: "mcp_notes_mcp",
              display_name: "Notes MCP",
              state: McpCardState.OnNoTools,
              enabled: true,
              connected: true,
              card_managed: true,
              sends_always_ask: true,
              packaged: false,
              allowed_count: 0,
              tools: [
                { name: "read_note", kind: "send", allowed: false },
                { name: "search_notes", kind: "send", allowed: false },
              ],
            },
            {
              server: "ext-mcp",
              connector_id: "mcp_ext_mcp",
              display_name: "Packaged MCP",
              state: McpCardState.InstalledOff,
              enabled: false,
              connected: false,
              card_managed: true,
              sends_always_ask: true,
              packaged: true,
              package: "Built-in Pack",
              allowed_count: 0,
              tools: [{ name: "ext_tool", kind: "send", allowed: false }],
            },
          ],
        });
      }
      if (path === "/api/capabilities/mail/connections" && method === "GET") {
        return jsonResp({
          connections: [{ connection_id: "m-1", service: "gmail_readonly", label: "Work Gmail", revision: 3, state: "active", scope_status: "verified" }],
        });
      }
      if (path === "/api/capabilities/mail/read-consents" && method === "GET") {
        return jsonResp({
          consents: [
            { consent_id: "mc-1", connection_id: "m-1", state: "active", source_read_allowed: true, model_egress_allowed: false, expires_at: "2099-01-01T00:00:00Z" },
            { consent_id: "mc-expired", connection_id: "m-1", state: "active", source_read_allowed: true, model_egress_allowed: false, expires_at: "2020-01-01T00:00:00Z" },
          ],
        });
      }
      if (path === "/api/calendar/connections" && method === "GET") {
        return jsonResp({
          connections: [{ connection_id: "c-1", service: "calendar_readonly", label: "Main Cal", revision: 5, state: "active" }],
        });
      }
      if (path === "/api/capabilities/github/activity" && method === "GET") {
        return jsonResp({
          source: { id: "gh-src-1", state: "active", revision: 2, identity_login: "alice" },
        });
      }
      if (path === "/api/capabilities/forgejo/connection" && method === "GET") {
        return jsonResp({ configured: true, connection_id: "f-1", revision: 7, state: "active", provider_login: "alice-fj", read_consent_active: true });
      }
      if (path === "/api/telegram/status" && method === "GET") {
        return jsonResp({ configured: true, pairing_state: "active", transport_mode: "injected_recording" });
      }
      if (path === "/api/telegram/outbox" && method === "GET") {
        return jsonResp({ outbox: [{ id: "ob-1", status: "queued" }] });
      }
      return jsonResp({ ok: true });
    });

    render(<ConnectorsTab bridge={makeBridge({ apiFetch })} />);

    // Verify parallel load of all surfaces
    await waitFor(() => expect(screen.getByText("Work Gmail")).toBeTruthy());
    expect(screen.getByText("Main Cal")).toBeTruthy();
    expect(screen.getByText("Login: alice")).toBeTruthy();
    expect(screen.getByText(/alice-fj/)).toBeTruthy();
    expect(screen.getByText(/Outbox items: 1/)).toBeTruthy();
    expect(screen.getByText("alice@example.com")).toBeTruthy();
    expect(screen.getByText("Notes MCP")).toBeTruthy();

    // Packaged MCP card controls are read-only / disabled
    const extCard = screen.getByTestId("mcp-card-ext-mcp");
    expect(within(extCard).getByText("Packaged")).toBeTruthy();
    expect((within(extCard).getByRole("button", { name: "Turn On" }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(extCard).getByRole("button", { name: "Check Again" }) as HTMLButtonElement).disabled).toBe(true);

    // Gmail Verify + Disconnect payloads + expired consent ignored
    const gmailCard = screen.getByTestId("connector-card-gmail");
    expect(within(gmailCard).getByText(/Active consents: 1/)).toBeTruthy();
    fireEvent.click(within(gmailCard).getByRole("button", { name: "Verify" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/mail/connections/m-1/verify");
      expect(call?.method).toBe("POST");
      const parsed = JSON.parse(call!.body!);
      expect(parsed.expected_revision).toBe(3);
      expect(typeof parsed.request_uuid).toBe("string");
    });

    fireEvent.click(within(gmailCard).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/mail/connections/m-1" && c.method === "DELETE");
      expect(call).toBeTruthy();
      const parsed = JSON.parse(call!.body!);
      expect(parsed.expected_revision).toBe(3);
      expect(typeof parsed.idempotency_key).toBe("string");
    });

    // GitHub check & revoke
    const ghCard = screen.getByTestId("connector-card-github");
    fireEvent.click(within(ghCard).getByRole("button", { name: "Check gh login" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/github/activity/gh/check");
      expect(JSON.parse(call!.body!)).toEqual({ acknowledge_gh_login_check: true });
    });

    fireEvent.click(within(ghCard).getByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/github/activity/revoke");
      expect(JSON.parse(call!.body!)).toEqual({ expected_revision: 2 });
    });

    // Forgejo revoke
    const fjCard = screen.getByTestId("connector-card-forgejo");
    fireEvent.click(within(fjCard).getByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/forgejo/connection/revoke");
      expect(JSON.parse(call!.body!)).toEqual({ expected_revision: 7 });
    });

    // Telegram revoke (no body)
    const tgCard = screen.getByTestId("connector-card-telegram");
    fireEvent.click(within(tgCard).getByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/telegram/revoke");
      expect(call?.method).toBe("POST");
      expect(call?.body).toBeUndefined();
    });

    // Reviewed connector disconnect (enabled for ready, disabled for revoked) & grant revoke
    const reviewedList = screen.getByTestId("reviewed-connectors-list");
    const disconnectButtons = within(reviewedList).getAllByRole("button", { name: "Disconnect" }) as HTMLButtonElement[];
    expect(disconnectButtons).toHaveLength(2);
    expect(disconnectButtons[0].disabled).toBe(false);
    expect(disconnectButtons[1].disabled).toBe(true);
    fireEvent.click(disconnectButtons[0]);
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/connectors/connections/rc-1/disconnect");
      expect(JSON.parse(call!.body!)).toEqual({ expected_revision: 4 });
    });
    fireEvent.click(within(reviewedList).getByRole("button", { name: "Revoke Grant" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/connectors/grants/rg-1/revoke");
      expect(JSON.parse(call!.body!)).toEqual({ expected_revision: 2 });
    });

    // MCP install card
    fireEvent.change(screen.getByLabelText("MCP Server Name"), { target: { value: "docs-mcp" } });
    fireEvent.change(screen.getByLabelText("MCP Server URL"), { target: { value: "http://127.0.0.1:9001/mcp" } });
    fireEvent.click(screen.getByRole("button", { name: "Install Card" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/connectors/mcp" && c.method === "POST");
      expect(JSON.parse(call!.body!)).toEqual({
        name: "docs-mcp",
        url: "http://127.0.0.1:9001/mcp",
        description: "",
      });
    });

    // MCP tool allowlist save
    const notesCard = screen.getByTestId("mcp-card-notes-mcp");
    const checkbox = within(notesCard).getByLabelText(/read_note/) as HTMLInputElement;
    fireEvent.click(checkbox);
    fireEvent.click(within(notesCard).getByRole("button", { name: "Save Allowed Tools" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/connectors/mcp/notes-mcp/tools");
      expect(JSON.parse(call!.body!)).toEqual({ allowed: ["read_note"] });
    });

    // MCP check again
    fireEvent.click(within(notesCard).getByRole("button", { name: "Check Again" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/connectors/mcp/notes-mcp/check-again");
      expect(call?.method).toBe("POST");
    });
  });

  it("isolates per-section failures using humanized errors without breaking healthy cards", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/calendar/connections") {
        return jsonResp({ detail: "connection refused" }, 503);
      }
      if (path === "/api/connectors") return jsonResp({ connectors: [] });
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "stopped", revision: 0 } });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
      if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      return jsonResp({}, 404);
    });

    render(<ConnectorsTab bridge={makeBridge({ apiFetch })} />);

    await waitFor(() => expect(screen.getByTestId("connector-card-calendar")).toBeTruthy());
    const calCard = screen.getByTestId("connector-card-calendar");
    await waitFor(() => expect(within(calCard).getByText(/Seraph server is starting up or unreachable/i)).toBeTruthy());
    expect(screen.getByTestId("connector-card-telegram")).toBeTruthy();
    expect(within(screen.getByTestId("connector-card-telegram")).getByText("Not Connected")).toBeTruthy();
  });

  it("drives the 2-step Telegram setup flow and briefing delivery toggle", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    let tgState: Record<string, unknown> = {
      configured: false,
      pairing_state: "unpaired",
      transport_mode: "unavailable",
    };
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/telegram/status") return jsonResp(tgState);
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      if (path === "/api/telegram/bot-token" && method === "POST") {
        tgState = {
          configured: false,
          pairing_state: "awaiting_start",
          bot_username: "my_seraph_bot",
          deep_link: "https://t.me/my_seraph_bot?start=abc123",
          transport_mode: "live_http",
          live_transport: true,
        };
        return jsonResp(tgState);
      }
      if (path === "/api/telegram/poll-live" && method === "POST") {
        tgState = {
          configured: true,
          pairing_state: "active",
          bot_username: "my_seraph_bot",
          briefing_route_enabled: false,
          transport_mode: "live_http",
          live_transport: true,
        };
        return jsonResp({ status: "accepted" });
      }
      if (path === "/api/telegram/test-send" && method === "POST") {
        return jsonResp({ status: "delivered" });
      }
      if (path === "/api/telegram/briefing-route" && method === "POST") {
        tgState = { ...tgState, briefing_route_enabled: true };
        return jsonResp({ briefing_route_enabled: true });
      }
      if (path === "/api/connectors") return jsonResp({ connectors: [] });
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "stopped", revision: 0 } });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
      return jsonResp({}, 200);
    });

    render(<ConnectorsTab bridge={makeBridge({ apiFetch })} />);
    await waitFor(() => expect(screen.getByTestId("telegram-step-1")).toBeTruthy());

    fireEvent.change(screen.getByLabelText("Telegram Bot Token"), {
      target: { value: "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_12345" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Connect Bot" }));

    await waitFor(() => expect(screen.getByTestId("telegram-step-2")).toBeTruthy());
    expect(screen.getByRole("link", { name: /@my_seraph_bot/i }).getAttribute("href")).toBe(
      "https://t.me/my_seraph_bot?start=abc123",
    );

    fireEvent.click(screen.getByRole("button", { name: "Check Connection" }));
    await waitFor(() => expect(within(screen.getByTestId("connector-card-telegram")).getByText("Connected")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "Send Test Message" }));
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/api/telegram/test-send" && c.method === "POST")).toBe(true),
    );

    fireEvent.click(screen.getByLabelText("Deliver daily briefings to Telegram"));
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/api/telegram/briefing-route" && c.body === JSON.stringify({ enabled: true }))).toBe(true),
    );
  });

  it("makes zero API calls when mobile pairing is active", async () => {
    const apiFetch = vi.fn(async () => jsonResp({}));
    render(
      <ConnectorsTab
        bridge={makeBridge({
          platform: HostPlatform.TauriIos,
          apiFetch,
          getMobilePairingStatus: async () => ({
            configured: true,
            origin: "https://host.ts.net",
            pairing_id_prefix: "pair-",
          }),
        })}
      />,
    );
    await waitFor(() => expect(apiFetch).not.toHaveBeenCalled());
  });

  it("focuses targeted card, hides Connect on non-runtime connectors, enforces oauth2_pkce + safe authorize URL, and wires Forgejo Vault setup", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => ({}) as Window);
    try {
      const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
        const method = (init?.method ?? "GET").toUpperCase();
        calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
        if (path === "/api/connectors" && method === "GET") {
          return jsonResp({
            connectors: [
              {
                connector_id: "gmail",
                display_name: "Gmail",
                enabled: true,
                runtime: false,
                available: true,
                auth_methods: [{ id: "google", kind: "oauth2_imported", revoke_supported: true }],
                connections: [],
              },
              {
                connector_id: "slack",
                display_name: "Slack",
                enabled: true,
                runtime: true,
                available: true,
                auth_methods: [{ id: "slack_pkce", kind: "oauth2_pkce", revoke_supported: true }],
                connections: [],
              },
            ],
          });
        }
        if (path === "/api/connectors/slack/connect" && method === "POST") {
          return jsonResp({
            connection_id: "c-new",
            revision: 1,
            authorize_url: "https://slack.com/oauth/v2/authorize?state=abc",
          });
        }
        if (path === "/api/capabilities/forgejo/connection" && method === "PUT") {
          return jsonResp({ configured: true, revision: 1, state: "configured" });
        }
        if (path === "/api/capabilities/forgejo/connection" && method === "GET") {
          return jsonResp({ configured: false, revision: 0, state: "configured" });
        }
        if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
        if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
        if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
        if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
        if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "stopped", revision: 0 } });
        if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
        if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
        return jsonResp({}, 200);
      });

      render(<ConnectorsTab bridge={makeBridge({ apiFetch })} focusTarget="connector:gmail" />);
      const gmailCard = await screen.findByTestId("connector-card-gmail");
      expect(gmailCard.getAttribute("data-focused")).toBe("true");
      // Non-runtime oauth2_imported gmail must NOT render a broken Connect Gmail button.
      expect(within(gmailCard).queryByRole("button", { name: "Connect Gmail" })).toBeNull();

      const reviewedList = await screen.findByTestId("reviewed-connectors-list");
      expect(within(reviewedList).getAllByText("Not connected").length).toBeGreaterThanOrEqual(1);

      const connectBtn = await within(reviewedList).findByRole("button", { name: "Connect" });
      fireEvent.click(connectBtn);
      await waitFor(() =>
        expect(
          calls.some(
            (c) =>
              c.path === "/api/connectors/slack/connect"
              && c.method === "POST"
              && c.body === JSON.stringify({ auth_method: "slack_pkce" }),
          ),
        ).toBe(true),
      );
      expect(openSpy).toHaveBeenCalledWith(
        "https://slack.com/oauth/v2/authorize?state=abc",
        "_blank",
        "noopener,noreferrer",
      );

      fireEvent.change(screen.getByLabelText("Forgejo Vault Key"), {
        target: { value: "forgejo.credentials" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Connect Forgejo" }));
      await waitFor(() =>
        expect(
          calls.some(
            (c) =>
              c.path === "/api/capabilities/forgejo/connection"
              && c.method === "PUT"
              && c.body === JSON.stringify({ vault_key: "forgejo.credentials", expected_revision: 0 }),
          ),
        ).toBe(true),
      );
    } finally {
      openSpy.mockRestore();
    }
  });

  it("fails closed on unsafe authorize_url and distinguishes Reconnect needed and Revoked badges", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    try {
      const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/connectors" && method === "GET") {
          return jsonResp({
            connectors: [
              {
                connector_id: "slack",
                display_name: "Slack",
                enabled: true,
                runtime: true,
                available: true,
                auth_methods: [{ id: "slack_pkce", kind: "oauth2_pkce", revoke_supported: true }],
                connections: [],
              },
              {
                connector_id: "m365",
                display_name: "Microsoft 365",
                enabled: true,
                runtime: true,
                available: true,
                connections: [
                  {
                    connection_id: "c-recon",
                    connector_id: "m365",
                    state: "needs_reconnect",
                    revision: 1,
                  },
                ],
              },
              {
                connector_id: "old",
                display_name: "Old Conn",
                enabled: true,
                runtime: false,
                available: true,
                connections: [
                  {
                    connection_id: "c-old",
                    connector_id: "old",
                    state: "revoked",
                    revision: 2,
                  },
                ],
              },
            ],
          });
        }
        if (path === "/api/connectors/slack/connect" && method === "POST") {
          return jsonResp({
            connection_id: "c-bad",
            revision: 1,
            authorize_url: "https://user:pass@slack.com/oauth/authorize",
          });
        }
        if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
        if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
        if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
        if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
        if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "stopped", revision: 0 } });
        if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
        if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
        if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
        return jsonResp({}, 200);
      });

      render(<ConnectorsTab bridge={makeBridge({ apiFetch })} />);
      const reviewedList = await screen.findByTestId("reviewed-connectors-list");
      expect(within(reviewedList).getByText("Reconnect needed")).toBeTruthy();
      expect(within(reviewedList).getByText("Revoked")).toBeTruthy();

      fireEvent.click(within(reviewedList).getByRole("button", { name: "Connect" }));
      await waitFor(() =>
        expect(screen.getByText(/Invalid or unsupported sign-in URL/i)).toBeTruthy(),
      );
      expect(openSpy).not.toHaveBeenCalled();
    } finally {
      openSpy.mockRestore();
    }
  });

  it("creates a read grant with manifest capability_id, integer how_far_back, deduplicated list selectors, default model_egress_allowed=false, and stays open on 409", async () => {
    const grantPosts: Array<Record<string, unknown>> = [];
    let failFirst = true;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (path === "/api/connectors" && method === "GET") {
        return jsonResp({
          connectors: [
            {
              connector_id: "slack",
              display_name: "Slack",
              enabled: true,
              runtime: true,
              available: true,
              capabilities: [
                {
                  id: "slack.messages.read",
                  kind: "read",
                  grant_selectors: ["channel", "how_far_back"],
                },
              ],
              connections: [
                {
                  connection_id: "c-slack-1",
                  connector_id: "slack",
                  account_label: "acme-team",
                  state: "active",
                  revision: 3,
                  grants: [],
                },
              ],
            },
          ],
        });
      }
      if (path === "/api/connectors/connections/c-slack-1/grants" && method === "POST") {
        const parsed = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        grantPosts.push(parsed);
        if (failFirst) {
          failFirst = false;
          return jsonResp({ detail: { code: "connector_selectors_invalid" } }, 409);
        }
        return jsonResp({ grant: { grant_id: "g-1", state: "active", revision: 1 } }, 201);
      }
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "stopped", revision: 0 } });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
      if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      return jsonResp({}, 200);
    });

    render(<ConnectorsTab bridge={makeBridge({ apiFetch })} />);
    const reviewedList = await screen.findByTestId("reviewed-connectors-list");
    fireEvent.click(within(reviewedList).getByRole("button", { name: "Grant Read Access" }));

    const form = await screen.findByTestId("connector-grant-form-c-slack-1");
    fireEvent.change(within(form).getByLabelText("Grant selector channel"), {
      target: { value: "general, research, general" },
    });

    // First submit returns 409 -> form stays open
    fireEvent.click(within(form).getByRole("button", { name: "Save Grant" }));
    await waitFor(() => expect(grantPosts).toHaveLength(1));
    expect(screen.getByTestId("connector-grant-form-c-slack-1")).toBeInTheDocument();
    expect(grantPosts[0]).toEqual({
      capability_id: "slack.messages.read",
      expected_connection_revision: 3,
      selectors: { how_far_back: 7, channel: ["general", "research"] },
      model_egress_allowed: false,
    });

    // Second submit succeeds -> form closes
    fireEvent.click(within(form).getByRole("button", { name: "Save Grant" }));
    await waitFor(() => expect(grantPosts).toHaveLength(2));
    await waitFor(() =>
      expect(screen.queryByTestId("connector-grant-form-c-slack-1")).not.toBeInTheDocument(),
    );
  });

  it("qualifies gh auth login copy with the Seraph host and shows plain-English ownership guidance", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/capabilities/github/activity") {
        return jsonResp({
          source: { state: "not_connected", revision: 0 },
          ownership_required: true,
          message: "This login has no ownership identity.",
        });
      }
      if (path === "/api/capabilities/github/activity/gh/check") {
        return jsonResp({ ok: true });
      }
      if (path === "/api/connectors") return jsonResp({ connectors: [] });
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
      if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      return jsonResp({}, 200);
    });

    const bridge = makeBridge({
      apiFetch,
      getEdgeStatus: async () => ({
        platform: HostPlatform.TauriMacos,
        audioOwnership: AudioOwnership.Native,
        sttMode: "apple_speech_on_device" as never,
        whisperkitAvailable: false,
        appleSpeechAvailable: true,
        edgePaired: true,
        edgeDaemonRunning: true,
        mcpBridgeRunning: false,
        backendOrigin: "https://jupyter.ts.net",
        hotkey: "Option+Space",
        lastHudPopMs: null,
      }),
    });

    const onOpenAccountRecovery = vi.fn();
    render(<ConnectorsTab bridge={bridge} onOpenAccountRecovery={onOpenAccountRecovery} />);
    const guidance = await screen.findByTestId("github-ownership-guidance");
    expect(guidance.textContent).toContain("Set up account ownership");
    expect(guidance.textContent).not.toContain("bar above the cockpit");

    fireEvent.click(screen.getByTestId("github-setup-ownership-btn"));
    expect(onOpenAccountRecovery).toHaveBeenCalledTimes(1);

    const ghCard = screen.getByTestId("connector-card-github");
    fireEvent.click(within(ghCard).getByRole("button", { name: "Check gh login" }));
    const notice = await screen.findByTestId("connectors-notice");
    expect(notice.textContent).toContain("Checked gh login on Seraph host (jupyter.ts.net).");
  });

  it("renders Desktop Google OAuth browser handoff for Gmail & Calendar with strict https validation", async () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue({} as Window);
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/connectors") return jsonResp({ connectors: [] });
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "off" } });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
      if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      return jsonResp({}, 200);
    });

    const httpsBridge = makeBridge({
      platform: HostPlatform.TauriMacos,
      apiFetch,
      getEdgeStatus: async () => ({
        platform: HostPlatform.TauriMacos,
        audioOwnership: AudioOwnership.Native,
        sttMode: "apple_speech_on_device" as never,
        whisperkitAvailable: false,
        appleSpeechAvailable: true,
        edgePaired: true,
        edgeDaemonRunning: true,
        mcpBridgeRunning: false,
        backendOrigin: "https://jupyter.ts.net",
        hotkey: "Option+Space",
        lastHudPopMs: null,
      }),
    });

    const { unmount } = render(<ConnectorsTab bridge={httpsBridge} />);
    const gmailBtn = await screen.findByTestId("gmail-desktop-oauth-btn");
    const calBtn = await screen.findByTestId("calendar-desktop-oauth-btn");
    await waitFor(() => expect((gmailBtn as HTMLButtonElement).disabled).toBe(false));
    expect((calBtn as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(gmailBtn);
    expect(openSpy).toHaveBeenCalledWith(
      "https://jupyter.ts.net/?settings=connectors",
      "_blank",
      "noopener,noreferrer",
    );

    const callsBeforeRefresh = apiFetch.mock.calls.length;
    fireEvent.click(screen.getByTestId("gmail-check-status-btn"));
    await waitFor(() => expect(apiFetch.mock.calls.length).toBeGreaterThan(callsBeforeRefresh));
    unmount();

    // Non-HTTPS origin must fail closed (button disabled)
    const httpBridge = makeBridge({
      platform: HostPlatform.TauriMacos,
      apiFetch,
      getEdgeStatus: async () => ({
        platform: HostPlatform.TauriMacos,
        audioOwnership: AudioOwnership.Native,
        sttMode: "apple_speech_on_device" as never,
        whisperkitAvailable: false,
        appleSpeechAvailable: true,
        edgePaired: true,
        edgeDaemonRunning: true,
        mcpBridgeRunning: false,
        backendOrigin: "http://127.0.0.1:8004",
        hotkey: "Option+Space",
        lastHudPopMs: null,
      }),
    });
    render(<ConnectorsTab bridge={httpBridge} />);
    const disabledBtn = await screen.findByTestId("gmail-desktop-oauth-btn");
    expect((disabledBtn as HTMLButtonElement).disabled).toBe(true);
    openSpy.mockRestore();
  });
});
