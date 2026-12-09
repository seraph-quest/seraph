import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CalendarConnectionPanel, calendarCard } from "./CalendarConnectionPanel";
import { MailConnectionPanel, mailCard } from "./MailConnectionPanel";
import { GitHubConnectionPanel, githubCard } from "./GitHubConnectionPanel";
import { ForgejoTitlePanel, forgejoCard } from "./ForgejoTitlePanel";
import { MoltbookConnectionPanel, moltbookCard } from "./MoltbookConnectionPanel";
import { DaemonStatus } from "./DaemonStatus";
import { AccountCard, CARD_MAYBE_STALE, SettingsDeepLinkContext, useCardDetails } from "./settingsLayout";

// #1280 PR 4: every Accounts card leads with one plain status line and at most
// one button; everything else sits under a closed Details.

const NO_JARGON = /_|revision|fingerprint|sha256|\/api\//i;

afterEach(() => { vi.unstubAllGlobals(); sessionStorage.clear(); });

/** Answer GETs by URL suffix; everything else is a 404 the panels already handle. */
function routes(table: Record<string, unknown>, onPost?: (url: string) => Promise<Response> | undefined) {
  return vi.fn((input: unknown, init?: RequestInit) => {
    const url = String(input);
    if (init?.method && init.method !== "GET") {
      const answer = onPost?.(url);
      if (answer) return answer;
    }
    const hit = Object.keys(table).find((suffix) => url.endsWith(suffix));
    return Promise.resolve(hit
      ? new Response(JSON.stringify(table[hit]), { status: 200 })
      : new Response(JSON.stringify({ detail: { code: "not_found" } }), { status: 404 }));
  });
}

/** Render a card, check its Details starts closed, then press its one button and check where focus lands. */
async function revealsOnto(view: ReturnType<typeof render>, status: string, button: string, focused: () => HTMLElement) {
  expect(await screen.findByText(status)).toBeInTheDocument();
  const details = view.container.querySelector("details") as HTMLDetailsElement;
  expect(details.open).toBe(false);
  const fetchMock = vi.mocked(fetch);
  const callsBefore = fetchMock.mock.calls.length;
  fireEvent.click(screen.getAllByRole("button", { name: button })[0]);
  expect(details.open).toBe(true);
  // The card's button only opens Details: it sends nothing.
  const sent = fetchMock.mock.calls.slice(callsBefore).filter(([, init]) => ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() !== "GET");
  expect(sent).toEqual([]);
  expect(focused()).toHaveFocus();
  expect(screen.queryAllByRole("button", { name: button }).filter((node) => !details.contains(node))).toHaveLength(0);
  return details;
}

const calendarConnection = (state: string, label = "Work calendar") => ({
  connection_id: `c-${label}`, service: "calendar_readonly", label, credential_fingerprint: "f", state, revision: 2,
  created_at: "2026-09-30T09:00:00Z", updated_at: "2026-09-30T09:30:00Z",
}) as never;

const mailConnection = (state: string, label = "Personal") => ({
  connection_id: `m-${label}`, service: "gmail_readonly", label, revision: 1, state, scope_status: "declared",
  declared_scopes: [], provider_scopes_verified: false, verified_setup_job_id: null,
}) as never;

describe("Calendar card", () => {
  it.each([
    [[], true, null, false, "checking", "Checking calendar…"],
    [[], false, "unavailable", false, "unreadable", "Seraph can't read the calendar connection."],
    [[], false, null, false, "none", "Not connected."],
    [[calendarConnection("revoked")], false, null, false, "none", "Not connected."],
    [[calendarConnection("active")], false, null, false, "connected", "Connected: Work calendar."],
    [[calendarConnection("active"), calendarConnection("active", "Home")], false, null, false, "connected", "Connected: 2 calendars."],
    [[calendarConnection("expired")], false, null, false, "attention", "Calendar needs attention."],
    [[calendarConnection("active")], false, null, true, "unconfirmed", "Setup isn't confirmed yet."],
  ])("%#: picks the first state that applies", (connections, loading, error, unconfirmed, kind, status) => {
    const card = calendarCard(connections as never, loading as boolean, error as string | null, unconfirmed as boolean);
    expect(card.kind).toBe(kind);
    expect(card.status).toBe(status);
    expect(`${card.status} ${card.detail ?? ""}`).not.toMatch(NO_JARGON);
  });

  it("marks a stuck or revoked last state when a refresh fails, too", () => {
    const stale = "Seraph can't refresh this right now. This is the last state it saw.";
    expect(calendarCard([calendarConnection("expired")], false, "unavailable", false)).toMatchObject({ kind: "attention", tone: "warn" });
    expect(calendarCard([calendarConnection("expired")], false, "unavailable", false).detail).toContain(stale);
    expect(calendarCard([calendarConnection("revoked")], false, "unavailable", false)).toMatchObject({ kind: "none", tone: "warn", detail: stale });
    expect(mailCard([mailConnection("expired")], false, "unavailable", false).detail).toContain(stale);
    expect(mailCard([mailConnection("revoked")], false, "unavailable", false)).toMatchObject({ kind: "none", tone: "warn", detail: stale });
    // Without a failed read, these stay as they were.
    expect(calendarCard([calendarConnection("revoked")], false, null, false)).toMatchObject({ tone: "off" });
    expect(mailCard([mailConnection("expired")], false, null, false).detail).not.toContain(stale);
  });

  it("marks last-known connections when a refresh fails", () => {
    expect(calendarCard([calendarConnection("active")], false, "unavailable", false)).toMatchObject({
      kind: "connected", tone: "warn", detail: "Seraph can't refresh this right now. This is the last state it saw.",
    });
  });

  it("asks for sign-in instead of offering a setup that can't be saved", () => {
    expect(calendarCard([], false, null, false, true)).toMatchObject({ kind: "signed-out", status: "Sign in to connect a calendar." });
  });

  it("names the stuck connection's state in plain words", () => {
    expect(calendarCard([calendarConnection("blocked_cleanup")], false, null, false).detail)
      .toBe("Work calendar is blocked until stored results are cleaned up.");
  });
});

describe("Mail card", () => {
  it.each([
    [[], true, null, false, "checking", "Checking Gmail…"],
    [[], false, "unavailable", false, "unreadable", "Seraph can't read the Gmail connection."],
    [[], false, null, false, "none", "Not connected."],
    [[mailConnection("active")], false, null, false, "connected", "Connected: Personal."],
    [[mailConnection("preparing")], false, null, false, "attention", "Gmail needs attention."],
    [[], false, null, true, "unconfirmed", "Setup isn't confirmed yet."],
  ])("%#: picks the first state that applies", (connections, loading, error, unconfirmed, kind, status) => {
    const card = mailCard(connections as never, loading as boolean, error as string | null, unconfirmed as boolean);
    expect(card.kind).toBe(kind);
    expect(card.status).toBe(status);
    expect(`${card.status} ${card.detail ?? ""}`).not.toMatch(NO_JARGON);
  });

  it("keeps last-known connections when a refresh fails, marked as the last state seen", () => {
    expect(mailCard([mailConnection("active")], false, "unavailable", false)).toMatchObject({
      kind: "connected", tone: "warn", detail: "Seraph can't refresh this right now. This is the last state it saw.",
    });
    expect(mailCard([mailConnection("active")], false, null, false)).toMatchObject({ tone: "good" });
  });

  it("asks for sign-in instead of offering a setup that can't be saved", () => {
    expect(mailCard([], false, null, false, true)).toMatchObject({ kind: "signed-out", status: "Sign in to connect Gmail." });
    expect(mailCard([mailConnection("active")], false, null, false, true).kind).toBe("connected");
  });
});

describe("GitHub card", () => {
  const base = { id: "g", repository: "acme/example", revision: 3, mode: "active", credential_configured: true, active_job_id: null };
  it.each([
    [null, null, "checking", "Checking GitHub…"],
    [null, "GitHub metadata unavailable.", "unreadable", "Seraph can't read GitHub's status."],
    [{ ...base, repository: null, consent: { state: "needs_consent", actions: [], root_bound: false } }, null, "no-repository", "Needs your OK. No repository chosen."],
    [{ ...base, consent: { state: "needs_consent", actions: [], root_bound: false } }, null, "needs-ok", "Needs your OK for acme/example."],
    [{ ...base, consent: { state: "github_consent_root_mismatch", actions: ["github_issue_write"], root_bound: false } }, null, "needs-ok", "Needs your OK again for acme/example. You signed in again."],
    [{ ...base, consent: { state: "active", actions: ["github_issue_write"], root_bound: true } }, null, "allowed", "Allowed for acme/example."],
  ])("%#: picks the first state that applies", (connection, error, kind, status) => {
    const card = githubCard(connection as never, error);
    if (connection) expect(card.tone).not.toBe("bad");
    expect(card.kind).toBe(kind);
    expect(card.status).toBe(status);
  });

  it("opens Details on the repository field from the card's button, which then steps aside", async () => {
    const metadata = { ...base, repository: null, consent: { state: "needs_consent", actions: [], root_bound: false } };
    vi.stubGlobal("fetch", vi.fn((url: unknown) => Promise.resolve(new Response(JSON.stringify(String(url).endsWith("/vault/keys") ? [] : metadata), { status: 200 }))));
    const { container } = render(<GitHubConnectionPanel ownerPrincipalId="owner-a" ownerSessionId="root-a"><p>activity</p></GitHubConnectionPanel>);
    await screen.findByText("Needs your OK. No repository chosen.");
    const details = container.querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(details).toContainElement(screen.getByText("activity"));
    expect(details).toContainElement(screen.getByText("Save explicit consent"));
    fireEvent.click(screen.getByRole("button", { name: "Choose repository" }));
    expect(details.open).toBe(true);
    expect(screen.getByLabelText("GitHub repository")).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Choose repository" })).not.toBeInTheDocument();
  });

  it("offers Try again when the status can't be read, and reads again", async () => {
    const fetch = vi.fn(() => Promise.resolve(new Response(JSON.stringify({ detail: { code: "github_unavailable" } }), { status: 503 })));
    vi.stubGlobal("fetch", fetch);
    render(<GitHubConnectionPanel ownerPrincipalId="owner-a" ownerSessionId="root-a" />);
    await screen.findByText("Seraph can't read GitHub's status.");
    const before = fetch.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: "Try again for GitHub" }));
    await waitFor(() => expect(fetch.mock.calls.length).toBeGreaterThan(before));
  });
});

describe("GitHub card after a failure", () => {
  it("marks the last-known line instead of showing it as current", () => {
    const allowed = { id: "g", repository: "acme/example", revision: 3, mode: "active", credential_configured: true, active_job_id: null, consent: { state: "active", actions: ["github_issue_write"], root_bound: true } };
    expect(githubCard(allowed as never, "Outcome unconfirmed. Refresh metadata before another submission."))
      .toMatchObject({ kind: "allowed", tone: "warn", detail: CARD_MAYBE_STALE });
  });
});

describe("Forgejo card", () => {
  const connection = (extra: Record<string, unknown>) => ({
    configured: true, connection_id: "f", revision: 1, state: "active", provider_user_id: 7, provider_login: "",
    read_consent_revision: 0, read_consent_active: false, available: true, no_learning: true, ...extra,
  }) as never;
  it.each([
    [null, null, true, null, false, "Sign in to set up Forgejo."],
    ["scope", null, false, null, false, "Checking Forgejo…"],
    ["scope", null, false, "Error: unavailable", false, "Seraph can't read Forgejo's status."],
    ["scope", connection({ configured: false }), true, null, false, "Off (optional)."],
    ["scope", connection({}), true, null, false, "Set up, account not verified."],
    ["scope", connection({ provider_login: "nat" }), true, null, false, "Signed in as nat. Reading needs your OK."],
    ["scope", connection({ provider_login: "nat", read_consent_active: true }), true, null, false, "Connected as nat."],
    ["scope", connection({ provider_login: "nat", read_consent_active: true }), true, null, true, "A request isn't confirmed yet."],
    ["scope", connection({ provider_login: "nat", state: "revoked" }), true, null, false, "Forgejo was disconnected. Set it up again to use it."],
  ])("%#: picks the first state that applies", (scope, value, loaded, error, unconfirmed, status) => {
    expect(forgejoCard(scope as string | null, value as never, loaded as boolean, error as string | null, unconfirmed as boolean).status).toBe(status);
  });

  it("offers only a button that opens Details, never one that saves", () => {
    expect(forgejoCard("scope", connection({}), true, null, false)).toMatchObject({ action: "Verify account", reveal: "forgejo-read-ack" });
    expect(forgejoCard("scope", connection({ provider_login: "nat", read_consent_active: true }), true, null, false).action).toBeUndefined();
  });

  it("points Verify account at the Goal the session job needs once reading is already allowed", () => {
    expect(forgejoCard("scope", connection({ read_consent_active: true }), true, null, false))
      .toMatchObject({ status: "Set up, account not verified.", reveal: "forgejo-goal" });
  });

  it("doesn't offer Verify account while Forgejo can't run the check", () => {
    expect(forgejoCard("scope", connection({ available: false }), true, null, false))
      .toMatchObject({ status: "Set up, but Forgejo isn't available to verify the account.", action: "Review", reveal: "forgejo-read-state" });
  });

  it("offers Try again whenever the first read is incomplete, even with a retained request", () => {
    expect(forgejoCard("scope", null, false, "Error: unavailable", true))
      .toMatchObject({ status: "Seraph can't read Forgejo's status.", action: "Try again", retry: true });
    // "Read current state" alone fills the connection but not the Goals or keys.
    expect(forgejoCard("scope", connection({ provider_login: "nat", read_consent_active: true }), false, null, false))
      .toMatchObject({ action: "Try again", retry: true });
  });

  it("marks a later failure on the card instead of showing the old line as current", () => {
    expect(forgejoCard("scope", connection({ provider_login: "nat", read_consent_active: true }), true, "Error: unavailable", false))
      .toMatchObject({ status: "Connected as nat.", tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("sends a revoked connection back to setup, not to an OK the backend would refuse", () => {
    expect(forgejoCard("scope", connection({ provider_login: "nat", state: "revoked" }), true, null, false))
      .toMatchObject({ tone: "off", action: "Set up", reveal: "forgejo-vault-key" });
  });
});

describe("Moltbook card", () => {
  const connection = (extra: Record<string, unknown>) => ({ configured: true, mode: "active", credential_is_consent: false, no_learning: true, ...extra }) as never;
  it.each([
    [null, null, null, false, "Sign in to set up Moltbook."],
    ["key", null, null, false, "Checking Moltbook…"],
    ["key", null, "Error: unavailable", false, "Seraph can't read Moltbook's status."],
    ["key", connection({ configured: false }), null, false, "Off (optional)."],
    ["key", connection({}), null, false, "Set up. Account not checked yet."],
    ["key", connection({ account_name: "seraph-bot" }), null, false, "Set up as seraph-bot."],
    ["key", connection({}), null, true, "A request isn't confirmed yet."],
    ["key", connection({ mode: "disabled", account_name: "seraph-bot" }), null, false, "Off."],
    ["key", connection({ mode: "pending_claim", account_name: "seraph-bot" }), null, false, "Set up as seraph-bot, but the account isn't claimed yet."],
    // Every import starts as pending_claim with no account name: the claim isn't known until a check.
    ["key", connection({ mode: "pending_claim" }), null, false, "Set up. Account not checked yet."],
  ])("%#: picks the first state that applies", (key, value, error, unconfirmed, status) => {
    expect(moltbookCard(key as string | null, value as never, error as string | null, unconfirmed as boolean).status).toBe(status);
  });

  it("keeps Try again while only part of the first read came back", () => {
    expect(moltbookCard("key", connection({ configured: false }), null, false, false)).toMatchObject({ kind: "unreadable" });
  });

  it("puts Try again before a retained request when the first read failed, and marks later failures", () => {
    expect(moltbookCard("key", null, "Error: unavailable", true)).toMatchObject({ kind: "unreadable" });
    expect(moltbookCard("key", connection({ account_name: "seraph-bot" }), "Error: unavailable", false))
      .toMatchObject({ status: "Set up as seraph-bot.", tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("never shows a disabled or unclaimed account as healthy", () => {
    expect(moltbookCard("key", connection({ mode: "disabled", account_name: "seraph-bot" }), null, false)).toMatchObject({ tone: "off", action: "Set up" });
    expect(moltbookCard("key", connection({ mode: "pending_claim", account_name: "seraph-bot" }), null, false).tone).toBe("warn");
  });
});

describe("Desktop card", () => {
  const continuity = (daemon: Record<string, unknown>) => new Response(JSON.stringify({
    daemon: { connected: false, last_post: null, active_window: null, has_screen_context: false, pending_notification_count: 0,
      last_native_notification_at: null, last_native_notification_title: null, last_native_notification_outcome: null, ...daemon },
    notifications: [], queued_insights: [], recent_interventions: [],
  }), { status: 200 });

  it.each([
    [{ connected: true }, "Desktop link is live.", true],
    [{ daemon_state: "disabled" }, "The desktop app is turned off.", false],
    [{ last_error_kind: "automation_permission_denied", recovery_hint: "Allow it in Privacy & Security." }, "The desktop app needs a permission.", false],
    [{ daemon_alive: true }, "The desktop app is running and waiting for a window.", false],
    [{}, "The desktop app isn't running.", false],
  ])("%#: says how the desktop link is", async (daemon, status, canTest) => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(continuity(daemon))));
    const { container } = render(<DaemonStatus><p>pairing</p></DaemonStatus>);
    expect(await screen.findByText(status)).toBeInTheDocument();
    const details = container.querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(details).toContainElement(screen.getByText("pairing"));
    // Details uses the card's name, never the old "Native" wording.
    expect(details).toHaveTextContent("Last desktop event");
    expect(details.textContent).not.toMatch(/Native Presence|Last native event/);
    // Exactly one "Send test notification": the card's while live, the one under Details otherwise.
    const buttons = screen.getAllByRole("button", { name: "Send test notification" });
    expect(buttons).toHaveLength(1);
    expect(details.contains(buttons[0])).toBe(!canTest);
  });

  it("says how many desktop notifications wait under Details", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(JSON.stringify({
      daemon: { connected: true, last_post: null, active_window: null, has_screen_context: false, pending_notification_count: 2,
        last_native_notification_at: null, last_native_notification_title: null, last_native_notification_outcome: null },
      notifications: [
        { id: "n1", intervention_id: null, title: "One", body: "b", intervention_type: null, urgency: null, created_at: "2026-12-01T00:00:00Z" },
        { id: "n2", intervention_id: null, title: "Two", body: "b", intervention_type: null, urgency: null, created_at: "2026-12-01T00:00:00Z" },
      ],
      queued_insights: [], recent_interventions: [],
    }), { status: 200 }))));
    render(<DaemonStatus />);
    expect(await screen.findByText("2 desktop notifications are waiting. They're under Details.")).toBeInTheDocument();
  });

  it("marks the line as last-known when a later read fails", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      const fetch = vi.fn()
        .mockResolvedValueOnce(continuity({ connected: true }))
        .mockResolvedValue(new Response("{}", { status: 503 }));
      vi.stubGlobal("fetch", fetch);
      render(<DaemonStatus />);
      expect(await screen.findByText("Desktop link is live.")).toBeInTheDocument();
      // The panel's existing poll runs again; advance the fake clock to it instead of waiting.
      await act(async () => { vi.advanceTimersByTime(10_000); });
      expect(await screen.findByText("Seraph can't refresh this right now. This is the last state it saw.")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says how to turn it on, not how to fix it, when it is off on purpose", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(continuity({ daemon_state: "disabled", recovery_hint: "Set DAEMON_ENABLED=true." }))));
    render(<DaemonStatus />);
    expect(await screen.findByText("How to turn it on is under Details.")).toBeInTheDocument();
  });

  it("lets a failed later read win over an earlier test result", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    try {
      vi.stubGlobal("fetch", vi.fn()
        .mockResolvedValueOnce(continuity({ connected: true }))
        .mockResolvedValue(new Response("{}", { status: 503 })));
      render(<DaemonStatus />);
      expect(await screen.findByText("Desktop link is live.")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Send test notification" }));
      expect(await screen.findByText("The test notification failed.")).toBeInTheDocument();
      await act(async () => { vi.advanceTimersByTime(10_000); });
      expect(await screen.findByText("Seraph can't refresh this right now. This is the last state it saw.")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("says when the status can't be read instead of waiting forever", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 503 }))));
    render(<DaemonStatus />);
    expect(await screen.findByText("Seraph can't read the desktop app's status.")).toBeInTheDocument();
  });
});

describe("Cards rendered with their panels", () => {
  it("Calendar: Connect calendar opens Details on the form; reschedule profiles live under Details", async () => {
    vi.stubGlobal("fetch", routes({ "/api/calendar/connections": { connections: [] } }));
    const view = render(<CalendarConnectionPanel ownerPrincipalId="p" ownerSessionId="s"><p>reschedule profiles</p></CalendarConnectionPanel>);
    const details = await revealsOnto(view, "Not connected.", "Connect calendar", () => screen.getByLabelText("Label"));
    expect(details).toContainElement(screen.getByText("reschedule profiles"));
  });

  it("Calendar: a save still in flight is not shown as unconfirmed", async () => {
    let release: (value: Response) => void = () => undefined;
    vi.stubGlobal("fetch", routes({ "/api/calendar/connections": { connections: [] } },
      (url) => url.endsWith("/api/calendar/connections") ? new Promise<Response>((resolve) => { release = resolve; }) : undefined));
    render(<CalendarConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    await screen.findByText("Not connected.");
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Work" } });
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "client" } });
    fireEvent.change(screen.getByLabelText("Refresh token"), { target: { value: "token" } });
    fireEvent.click(screen.getByRole("button", { name: "Save connection" }));
    await screen.findByRole("button", { name: "Saving…" });
    expect(screen.queryByText("Setup isn't confirmed yet.")).not.toBeInTheDocument();
    release(new Response(JSON.stringify({ detail: { code: "calendar_setup_invalid", message: "Invalid." } }), { status: 422 }));
    await screen.findByRole("button", { name: /Save connection|Retry exact setup/ });
  });

  it("Mail: Connect Gmail opens Details on the form; reply profiles live under Details", async () => {
    vi.stubGlobal("fetch", routes({ "/api/capabilities/mail/connections": { connections: [] }, "/api/capabilities/mail/watches": { watches: [] }, "/api/goals/tree": [] }));
    const view = render(<MailConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    const details = await revealsOnto(view, "Not connected.", "Connect Gmail", () => screen.getByLabelText("Label"));
    expect(details).toContainElement(screen.getByText("Gmail read-only Mail"));
  });

  it("Mail: a save still in flight is not shown as unconfirmed", async () => {
    let release: (value: Response) => void = () => undefined;
    vi.stubGlobal("fetch", routes({ "/api/capabilities/mail/connections": { connections: [] }, "/api/capabilities/mail/watches": { watches: [] }, "/api/goals/tree": [] },
      (url) => url.endsWith("/api/capabilities/mail/connections") ? new Promise<Response>((resolve) => { release = resolve; }) : undefined));
    render(<MailConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    await screen.findByText("Not connected.");
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Personal" } });
    fireEvent.change(screen.getByLabelText("Client ID"), { target: { value: "client" } });
    fireEvent.change(screen.getByLabelText("Refresh token"), { target: { value: "token" } });
    fireEvent.click(screen.getByRole("button", { name: "Save connection" }));
    await screen.findByRole("button", { name: "Saving…" });
    expect(screen.queryByText("Setup isn't confirmed yet.")).not.toBeInTheDocument();
    release(new Response(JSON.stringify({ detail: { code: "mail_setup_invalid", message: "Invalid." } }), { status: 422 }));
    await screen.findByRole("button", { name: /Save connection|Reconcile with metadata/ });
  });

  it("Forgejo: Set up opens Details on the credential picker", async () => {
    vi.stubGlobal("fetch", routes({
      "/api/capabilities/forgejo/connection": { configured: false, connection_id: null, revision: 0, state: "unconfigured", provider_user_id: null, provider_login: "", read_consent_revision: 0, read_consent_active: false, available: false, no_learning: true },
      "/api/goals/tree": [], "/api/vault/keys": [],
    }));
    const view = render(<ForgejoTitlePanel ownerPrincipalId="p" ownerSessionId="s" />);
    await revealsOnto(view, "Off (optional).", "Set up Forgejo", () => screen.getByLabelText("Forgejo credential Vault key"));
  });

  it("Forgejo: Try again re-runs the whole first load, so the card and pickers recover", async () => {
    let keysOk = false;
    const table = routes({
      "/api/capabilities/forgejo/connection": { configured: false, connection_id: null, revision: 0, state: "unconfigured", provider_user_id: null, provider_login: "", read_consent_revision: 0, read_consent_active: false, available: false, no_learning: true },
      "/api/goals/tree": [],
    });
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/vault/keys")
      ? Promise.resolve(keysOk ? new Response(JSON.stringify([{ key: "forgejo-token" }]), { status: 200 }) : new Response("{}", { status: 503 }))
      : table(input, init)));
    render(<ForgejoTitlePanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(await screen.findByText("Seraph can't read Forgejo's status.")).toBeInTheDocument();
    keysOk = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Forgejo" }));
    expect(await screen.findByText("Off (optional).")).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "forgejo-token" })).toBeInTheDocument();
  });

  it("Forgejo: Try again keeps a retained request and sends nothing", async () => {
    const retained = JSON.stringify({ method: "PUT", path: "/connection", body: { vault_key: "forgejo-token", expected_revision: 0 } });
    sessionStorage.setItem("seraph.forgejo.p.s.pending", retained);
    let keysOk = false;
    const table = routes({
      "/api/capabilities/forgejo/connection": { configured: false, connection_id: null, revision: 0, state: "unconfigured", provider_user_id: null, provider_login: "", read_consent_revision: 0, read_consent_active: false, available: false, no_learning: true },
      "/api/goals/tree": [],
    });
    const fetchMock = vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/vault/keys")
      ? Promise.resolve(keysOk ? new Response("[]", { status: 200 }) : new Response("{}", { status: 503 }))
      : table(input, init));
    vi.stubGlobal("fetch", fetchMock);
    render(<ForgejoTitlePanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(await screen.findByText("A request isn't confirmed yet. Try again, then check it under Details.")).toBeInTheDocument();
    keysOk = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Forgejo" }));
    expect(await screen.findByText("A request isn't confirmed yet.")).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => ((init as RequestInit | undefined)?.method ?? "GET") !== "GET")).toEqual([]);
    expect(sessionStorage.getItem("seraph.forgejo.p.s.pending")).toBe(retained);
    expect(screen.getByRole("button", { name: "Retry exact retained request" })).toBeInTheDocument();
  });

  it("Moltbook: Try again keeps a retained request and sends nothing", async () => {
    const key = "seraph.moltbook.v1:p:s";
    const retained = JSON.stringify({ method: "PUT", path: "/connection", body: { vault_key: "moltbook-token", request_key: "req-1", expected_revision: null } });
    sessionStorage.setItem(key, retained);
    let goalsOk = false;
    const table = routes({
      "/api/capabilities/moltbook/connection": { configured: false, mode: "off", credential_is_consent: false, no_learning: true },
      "/api/vault/keys": [],
    });
    const fetchMock = vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/goals/tree")
      ? Promise.resolve(goalsOk ? new Response("[]", { status: 200 }) : new Response("{}", { status: 503 }))
      : table(input, init));
    vi.stubGlobal("fetch", fetchMock);
    render(<MoltbookConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(await screen.findByText("A request isn't confirmed yet. Try again, then check it under Details.")).toBeInTheDocument();
    goalsOk = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Moltbook" }));
    expect(await screen.findByText("A request isn't confirmed yet.")).toBeInTheDocument();
    expect(fetchMock.mock.calls.filter(([, init]) => ((init as RequestInit | undefined)?.method ?? "GET") !== "GET")).toEqual([]);
    expect(sessionStorage.getItem(key)).toBe(retained);
    expect(screen.getByRole("button", { name: "Retry exact retained request" })).toBeInTheDocument();
  });

  it("Moltbook: the Details refresh alone doesn't hide Try again after a failed first read", async () => {
    const table = routes({
      "/api/capabilities/moltbook/connection": { configured: false, mode: "off", credential_is_consent: false, no_learning: true },
      "/api/vault/keys": [],
    });
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/goals/tree")
      ? Promise.resolve(new Response("{}", { status: 503 })) : table(input, init)));
    render(<MoltbookConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(await screen.findByText("Seraph can't read Moltbook's status.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh local metadata and original job" }));
    expect(await screen.findByText(/^off · /)).toBeInTheDocument();
    expect(screen.getByText("Seraph can't read Moltbook's status.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again for Moltbook" })).toBeInTheDocument();
  });

  it("Moltbook: the Details refresh waits for the first read, so the card can't flash an error", async () => {
    let release: (value: Response) => void = () => undefined;
    const table = routes({ "/api/vault/keys": [], "/api/goals/tree": [] });
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/capabilities/moltbook/connection")
      ? new Promise<Response>((resolve) => { release = resolve; }) : table(input, init)));
    render(<MoltbookConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(screen.getByText("Checking Moltbook…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh local metadata and original job" })).toBeDisabled();
    release(new Response(JSON.stringify({ configured: false, mode: "off", credential_is_consent: false, no_learning: true }), { status: 200 }));
    expect(await screen.findByText("Off (optional).")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh local metadata and original job" })).toBeEnabled();
  });

  it("Mail: says Checking, not Not connected, until the first read answers", async () => {
    // Hold every connections read until released; reads after that answer at once.
    const held: (() => void)[] = [];
    let released = false;
    const answer = () => new Response(JSON.stringify({ connections: [] }), { status: 200 });
    const release = () => { released = true; held.splice(0).forEach((resolve) => resolve()); };
    const table = routes({ "/api/capabilities/mail/watches": { watches: [] }, "/api/goals/tree": [] });
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => !String(input).endsWith("/api/capabilities/mail/connections") ? table(input, init)
      : released ? Promise.resolve(answer()) : new Promise<Response>((resolve) => { held.push(() => resolve(answer())); })));
    // The first paint, before any effect runs, must already say Checking.
    const firstPaint = renderToStaticMarkup(<MailConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(firstPaint).toContain("Checking Gmail…");
    expect(firstPaint).not.toContain("Not connected.");
    render(<MailConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(screen.getByText("Checking Gmail…")).toBeInTheDocument();
    release();
    expect(await screen.findByText("Not connected.")).toBeInTheDocument();
  });

  it("Mail: signing out during the first read leaves Checking for the sign-in line", async () => {
    const table = routes({ "/api/capabilities/mail/watches": { watches: [] }, "/api/goals/tree": [] });
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/capabilities/mail/connections")
      ? new Promise<Response>(() => undefined) : table(input, init)));
    const view = render(<MailConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(screen.getByText("Checking Gmail…")).toBeInTheDocument();
    view.rerender(<MailConnectionPanel ownerPrincipalId={null} ownerSessionId={null} />);
    expect(await screen.findByText("Sign in to connect Gmail.")).toBeInTheDocument();
  });

  it("names shared card buttons after their card", async () => {
    vi.stubGlobal("fetch", routes({
      "/api/capabilities/forgejo/connection": { configured: false, connection_id: null, revision: 0, state: "unconfigured", provider_user_id: null, provider_login: "", read_consent_revision: 0, read_consent_active: false, available: false, no_learning: true },
      "/api/capabilities/moltbook/connection": { configured: false, mode: "off", credential_is_consent: false, no_learning: true },
      "/api/goals/tree": [], "/api/vault/keys": [],
    }));
    render(<><ForgejoTitlePanel ownerPrincipalId="p" ownerSessionId="s" /><MoltbookConnectionPanel ownerPrincipalId="p" ownerSessionId="s" /></>);
    expect(await screen.findByRole("button", { name: "Set up Forgejo" })).toHaveTextContent(/^Set up$/);
    expect(await screen.findByRole("button", { name: "Set up Moltbook" })).toHaveTextContent(/^Set up$/);
  });

  it("Moltbook: Try again re-runs the whole first load, so the pickers fill", async () => {
    let goalsOk = false;
    const table = routes({
      "/api/capabilities/moltbook/connection": { configured: false, mode: "off", credential_is_consent: false, no_learning: true },
      "/api/vault/keys": [{ key: "moltbook-token" }],
    });
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => String(input).endsWith("/api/goals/tree")
      ? Promise.resolve(goalsOk ? new Response("[]", { status: 200 }) : new Response("{}", { status: 503 }))
      : table(input, init)));
    render(<MoltbookConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    expect(await screen.findByText("Seraph can't read Moltbook's status.")).toBeInTheDocument();
    goalsOk = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Moltbook" }));
    expect(await screen.findByText("Off (optional).")).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "moltbook-token" })).toBeInTheDocument();
  });

  it("Moltbook: Set up opens Details on the credential picker", async () => {
    vi.stubGlobal("fetch", routes({
      "/api/capabilities/moltbook/connection": { configured: false, mode: "off", credential_is_consent: false, no_learning: true },
      "/api/goals/tree": [], "/api/vault/keys": [],
    }));
    const view = render(<MoltbookConnectionPanel ownerPrincipalId="p" ownerSessionId="s" />);
    await revealsOnto(view, "Off (optional).", "Set up Moltbook", () => screen.getByLabelText("Moltbook Vault credential"));
  });
});

describe("Card wording", () => {
  it("keeps internal codes out of every status line", () => {
    const lines = [
      githubCard({ id: "g", repository: "acme/example", revision: 1, mode: "active", credential_configured: false, active_job_id: "job", consent: { state: "github_consent_root_mismatch", actions: [], root_bound: false } } as never, null),
      forgejoCard("scope", { configured: true, provider_login: "nat", read_consent_active: true, available: false, state: "blocked" } as never, true, null, false),
      moltbookCard("key", { configured: true, mode: "needs_claim", credential_is_consent: false, no_learning: true } as never, null, false),
    ];
    for (const card of lines) expect(`${card.status} ${card.detail ?? ""}`).not.toMatch(NO_JARGON);
  });

  it("GitHub asks for a credential before calling the connection allowed", () => {
    expect(githubCard({ id: "g", repository: "acme/example", revision: 1, mode: "active", credential_configured: false, active_job_id: null, consent: { state: "active", actions: ["github_issue_write"], root_bound: true } } as never, null))
      .toMatchObject({ kind: "no-credential", status: "Needs a credential for acme/example." });
  });

  it("Forgejo is not green while the site is unavailable", () => {
    expect(forgejoCard("scope", { configured: true, provider_login: "nat", read_consent_active: true, available: false, state: "active" } as never, true, null, false))
      .toMatchObject({ tone: "warn", status: "Signed in as nat, but Forgejo isn't available right now." });
  });
});

describe("Card Details", () => {
  function Card({ target }: { target: string }) {
    const details = useCardDetails();
    return (
      <AccountCard label="Desktop" status="Running." tone="good" details={details}
        action={<button type="button" onClick={() => details.reveal(target)}>Open</button>}>
        <button type="button" id="enabled-target">Enabled</button>
        <button type="button" id="disabled-target" disabled>Disabled</button>
      </AccountCard>
    );
  }

  it("follows the browser when it opens Details on its own, without toggling back", () => {
    const view = render(<Card target="enabled-target" />);
    const details = view.container.querySelector("details") as HTMLDetailsElement;
    details.open = true;
    fireEvent(details, new Event("toggle"));
    expect(details.open).toBe(true);
    // React state followed: one click on the summary now closes it.
    fireEvent.click(screen.getByLabelText("Desktop details"));
    expect(details.open).toBe(false);
  });

  it("keeps focus on the card when the field to focus is disabled", () => {
    render(<Card target="disabled-target" />);
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(screen.getByLabelText("Desktop details")).toHaveFocus();
  });

  it("opens when a deep link targets the card's group, and again for a repeated link", () => {
    const view = render(<SettingsDeepLinkContext.Provider value={null}><Card target="enabled-target" /></SettingsDeepLinkContext.Provider>);
    const details = view.container.querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    view.rerender(<SettingsDeepLinkContext.Provider value={1}><Card target="enabled-target" /></SettingsDeepLinkContext.Provider>);
    expect(details.open).toBe(true);
    fireEvent.click(screen.getByLabelText("Desktop details"));
    expect(details.open).toBe(false);
    view.rerender(<SettingsDeepLinkContext.Provider value={2}><Card target="enabled-target" /></SettingsDeepLinkContext.Provider>);
    expect(details.open).toBe(true);
  });
});
