import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, describe, expect, it, vi } from "vitest";
import { calendarCard } from "./CalendarConnectionPanel";
import { mailCard } from "./MailConnectionPanel";
import { GitHubConnectionPanel, githubCard } from "./GitHubConnectionPanel";
import { forgejoCard } from "./ForgejoTitlePanel";
import { moltbookCard } from "./MoltbookConnectionPanel";
import { DaemonStatus } from "./DaemonStatus";

// #1280 PR 4: every Accounts card leads with one plain status line and at most
// one button; everything else sits under a closed Details.

const NO_JARGON = /_|revision|fingerprint|sha256|\/api\//i;

afterEach(() => vi.unstubAllGlobals());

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

  it("keeps last-known connections when a refresh fails", () => {
    expect(mailCard([mailConnection("active")], false, "unavailable", false).kind).toBe("connected");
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
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(fetch.mock.calls.length).toBeGreaterThan(before));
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
  ])("%#: picks the first state that applies", (scope, value, loaded, error, unconfirmed, status) => {
    expect(forgejoCard(scope as string | null, value as never, loaded as boolean, error as string | null, unconfirmed as boolean).status).toBe(status);
  });

  it("offers only a button that opens Details, never one that saves", () => {
    expect(forgejoCard("scope", connection({}), true, null, false)).toMatchObject({ action: "Verify account", reveal: "forgejo-read-ack" });
    expect(forgejoCard("scope", connection({ provider_login: "nat", read_consent_active: true }), true, null, false).action).toBeUndefined();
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
  ])("%#: picks the first state that applies", (key, value, error, unconfirmed, status) => {
    expect(moltbookCard(key as string | null, value as never, error as string | null, unconfirmed as boolean).status).toBe(status);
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
    // Exactly one "Send test notification": the card's while live, the one under Details otherwise.
    const buttons = screen.getAllByRole("button", { name: "Send test notification" });
    expect(buttons).toHaveLength(1);
    expect(details.contains(buttons[0])).toBe(!canTest);
  });

  it("says when the status can't be read instead of waiting forever", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("{}", { status: 503 }))));
    render(<DaemonStatus />);
    expect(await screen.findByText("Seraph can't read the desktop app's status.")).toBeInTheDocument();
  });
});
