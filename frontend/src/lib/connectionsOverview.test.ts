import { afterEach, describe, expect, it, vi } from "vitest";

import {
  CONNECTION_SOURCES,
  connectionActionLabel,
  desktopRow,
  readConnectionSource,
  sortConnectionRows,
  unavailableRow,
  type ConnectionRow,
  type ConnectionSource,
} from "./connectionsOverview";

// Payloads in the shapes the endpoints return (the offline preview fixtures).
const TELEGRAM = { configured: true, pairing_state: "active", operator_id: 1, chat_id: 2, token_fingerprint: "preview",
  consent: { telegram_transit: { state: "missing", expires_at: null } }, transport_mode: "injected_recording", live_transport: false };
const calendarConnection = (id: string, label: string, state: string) => ({
  connection_id: id, service: "calendar_readonly", label, credential_fingerprint: "preview", state, revision: 2,
  created_at: "2026-12-01T09:00:00Z", updated_at: "2026-12-01T09:30:00Z",
});
const mailConnection = (id: string, label: string, state: string) => ({
  connection_id: id, service: "gmail_readonly", label, revision: 1, state, scope_status: "verified",
  declared_scopes: ["https://www.googleapis.com/auth/gmail.readonly"], provider_scopes_verified: true, verified_setup_job_id: null,
});
const GITHUB = { id: "preview", repository: "example/preview", revision: 1, mode: "active", credential_configured: true,
  active_job_id: null, consent: { state: "active", actions: ["github_issue_write"], root_bound: true } };
// With nothing saved, the backend's own values: github_followthrough._connection_payload with
// github_consent.projection, forgejo_controls.connection_view and moltbook_controls.connection_view.
const GITHUB_EMPTY = { id: null, repository: null, revision: 0, mode: "disabled", credential_configured: false,
  active_job_id: null, active_fence: null,
  consent: { state: "needs_consent", actions: [], root_bound: false, credential_is_consent: false } };
const FORGEJO_OFF = { configured: false, connection_id: null, revision: 0, state: "configured", provider_user_id: null,
  provider_login: "", read_consent_revision: 0, read_consent_active: false, available: false, no_learning: true };
const MOLTBOOK_OFF = { configured: false, mode: "disabled", credential_is_consent: false,
  remote_refresh: "explicit_finite_inspect_required", no_learning: true };

function source(id: string): ConnectionSource {
  const found = CONNECTION_SOURCES.find((entry) => entry.id === id);
  if (!found) throw new Error(`no source ${id}`);
  return found;
}

const brief = (rows: ConnectionRow[]) => rows.map(({ id, name, kind, status, line, section }) => ({ id, name, kind, status, line, section }));

describe("connection status readers", () => {
  it("reads each source from its existing status endpoint, in Accounts order", () => {
    expect(CONNECTION_SOURCES.map((entry) => [entry.id, entry.path, entry.section])).toEqual([
      ["telegram", "/api/telegram/status", "telegram"],
      ["calendar", "/api/calendar/connections", "calendar"],
      ["mail", "/api/capabilities/mail/connections", "mail"],
      ["github", "/api/capabilities/github/connection", "github"],
      ["forgejo", "/api/capabilities/forgejo/connection", "forgejo"],
      ["moltbook", "/api/capabilities/moltbook/connection", "moltbook"],
      ["connectors", "/api/connectors", "connectors"],
    ]);
  });

  it("Telegram: paired without the OK for notices needs attention, in the card's words", () => {
    expect(brief(source("telegram").rows(TELEGRAM))).toEqual([
      { id: "telegram", name: "Telegram", kind: "Telegram", status: "needs_attention", line: "Paired. Notices need your OK.", section: "telegram" },
    ]);
    const ready = { ...TELEGRAM, live_transport: true, consent: { telegram_transit: { state: "active", expires_at: null } } };
    expect(source("telegram").rows(ready)[0]).toMatchObject({ status: "connected", line: "Paired. Seraph may send you notices." });
    expect(source("telegram").rows({ ...TELEGRAM, pairing_state: "unpaired" })[0]).toMatchObject({ status: "not_connected", line: "Not paired." });
    // A reported problem raises the pill, and the line says so.
    expect(source("telegram").rows({ ...ready, last_error: "poll_failed" })[0])
      .toMatchObject({ status: "needs_attention", line: "Paired. Seraph may send you notices. Telegram reported a problem." });
    expect(() => source("telegram").rows({})).toThrow();
  });

  it("Calendar: one row per saved connection, revoked ones left out", () => {
    const rows = source("calendar").rows({ connections: [
      calendarConnection("c1", "Work calendar (preview)", "active"),
      calendarConnection("c2", "Old calendar", "revoked"),
      calendarConnection("c3", "Home calendar", "expired"),
    ] });
    expect(brief(rows)).toEqual([
      { id: "calendar:c1", name: "Work calendar (preview)", kind: "Calendar", status: "connected", line: "Connected. Read-only.", section: "calendar" },
      { id: "calendar:c3", name: "Home calendar", kind: "Calendar", status: "needs_attention", line: "This calendar has expired.", section: "calendar" },
    ]);
  });

  it("Calendar and Gmail: nothing connected is one Not connected row", () => {
    expect(brief(source("mail").rows({ connections: [] }))).toEqual([
      { id: "mail", name: "Gmail", kind: "Gmail", status: "not_connected", line: "Not connected.", section: "mail" },
    ]);
    expect(source("calendar").rows({ connections: [calendarConnection("c2", "Old", "revoked")] })).toMatchObject([{ status: "not_connected" }]);
    expect(source("mail").rows({ connections: [mailConnection("m1", "x@example.com", "blocked_cleanup")] })).toMatchObject([
      { name: "x@example.com", status: "needs_attention", line: "This Gmail account is blocked until stored results are cleaned up." },
    ]);
    // The same validators as the cards: an unexpected payload is a failed read.
    expect(() => source("mail").rows({ connections: [], extra: true })).toThrow();
  });

  it("GitHub: names the repository; a connection with nothing chosen is Not set up", () => {
    expect(brief(source("github").rows(GITHUB))).toEqual([
      { id: "github", name: "example/preview", kind: "GitHub", status: "connected", line: "Allowed for example/preview.", section: "github" },
    ]);
    expect(source("github").rows(GITHUB_EMPTY)).toMatchObject([{ name: "GitHub", status: "not_connected", line: "Not set up." }]);
    expect(source("github").rows({ ...GITHUB, credential_configured: false })).toMatchObject([
      { status: "needs_attention", line: "Needs a credential for example/preview." },
    ]);
    expect(() => source("github").rows({ repository: "x" })).toThrow();
  });

  it("Forgejo and Moltbook: off reads as Not set up, set up reads as the card does", () => {
    expect(source("forgejo").rows(FORGEJO_OFF)).toMatchObject([{ id: "forgejo", status: "not_connected", line: "Not set up." }]);
    expect(source("forgejo").rows({ ...FORGEJO_OFF, configured: true, state: "active", provider_login: "nat", read_consent_active: true, available: true }))
      .toMatchObject([{ name: "nat", status: "connected", line: "Connected as nat." }]);
    expect(source("forgejo").rows({ ...FORGEJO_OFF, configured: true, state: "revoked", provider_login: "nat" }))
      .toMatchObject([{ status: "not_connected", line: "Forgejo was disconnected. Set it up again to use it." }]);
    expect(source("moltbook").rows(MOLTBOOK_OFF)).toMatchObject([{ id: "moltbook", status: "not_connected", line: "Not set up." }]);
    expect(source("moltbook").rows({ ...MOLTBOOK_OFF, configured: true, mode: "pending_claim", account_name: "seraph-bot" }))
      .toMatchObject([{ name: "seraph-bot", status: "needs_attention", line: "Set up as seraph-bot, but the account isn't claimed yet." }]);
    expect(() => source("moltbook").rows({ ...MOLTBOOK_OFF, no_learning: false })).toThrow();
  });

  it("Connectors: one row per connector, none when none is listed", () => {
    expect(source("connectors").rows({ connectors: [] })).toEqual([]);
    const item = {
      connector_id: "chat", display_name: "Team Chat", enabled: true, available: true, profile_row: "r", runtime: true,
      unavailable_reason: null, auth_methods: [], scopes: [], data_classes: [], capabilities: [],
      connections: [{ connection_id: "k1", connector_id: "chat", auth_method: "oauth", account_label: "nat@example.com", granted_scopes: [],
        state: "needs_reconnect", revision: 1, login_pending: false, provider_revoke: null, grants: [], reads: [], sends: [] }],
    };
    expect(brief(source("connectors").rows({ connectors: [item] }))).toEqual([
      { id: "connector:chat", name: "nat@example.com", kind: "Team Chat", status: "needs_attention", line: "Team Chat stopped accepting Seraph's key.", section: "connectors" },
    ]);
    expect(() => source("connectors").rows({ connectors: [{ connector_id: "x" }] })).toThrow();
  });

  it("Desktop: from the continuity read, with checking and failed states", () => {
    expect(desktopRow({ status: { connected: true }, failed: false })).toMatchObject({ id: "desktop", status: "connected", line: "Desktop link is live.", section: "native" });
    expect(desktopRow({ status: null, failed: false })).toMatchObject({ status: "checking" });
    expect(desktopRow({ status: null, failed: true })).toMatchObject({ status: "unavailable" });
    // A failed refresh never shows the last state as current.
    expect(desktopRow({ status: { connected: true }, failed: true }))
      .toMatchObject({ status: "unavailable", line: "Seraph can't refresh this right now. Last seen: Desktop link is live." });
  });

  it("sorts what needs you first, then what is connected, keeping source order", () => {
    const row = (id: string, status: ConnectionRow["status"]): ConnectionRow => ({ id, name: id, kind: id, status, line: "", section: "accounts" });
    expect(sortConnectionRows([row("a", "not_connected"), row("b", "connected"), row("c", "needs_attention"), row("d", "connected"), row("e", "unavailable")])
      .map((entry) => entry.id)).toEqual(["c", "e", "b", "d", "a"]);
  });

  it("labels the action with the visible words and whose card it opens", () => {
    expect(connectionActionLabel({ id: "m", name: "x@example.com", kind: "Gmail", status: "connected", line: "", section: "mail" }))
      .toBe("Open in Settings: Gmail, x@example.com");
    expect(connectionActionLabel(unavailableRow(source("telegram")))).toBe("Open in Settings: Telegram");
  });
});

describe("readConnectionSource", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads the endpoint and maps its payload", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => GITHUB });
    vi.stubGlobal("fetch", fetchMock);
    const rows = await readConnectionSource(source("github"), new AbortController().signal);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/\/api\/capabilities\/github\/connection$/);
    expect(rows).toMatchObject([{ status: "connected" }]);
  });

  it("fails on an error status without reading the body", async () => {
    const json = vi.fn(async () => ({}));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 500, json }));
    await expect(readConnectionSource(source("github"), new AbortController().signal)).rejects.toThrow();
    expect(json).not.toHaveBeenCalled();
  });

  it("leaves the body unread once the read is aborted", async () => {
    const json = vi.fn(async () => GITHUB);
    let answer: (value: unknown) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise((resolve) => { answer = resolve; })));
    const controller = new AbortController();
    const read = readConnectionSource(source("github"), controller.signal);
    controller.abort();
    answer({ ok: true, status: 200, json });
    await expect(read).rejects.toMatchObject({ name: "AbortError" });
    expect(json).not.toHaveBeenCalled();
  });
});
