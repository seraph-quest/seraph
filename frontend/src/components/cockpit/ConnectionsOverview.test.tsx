import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ConnectionsOverview } from "./ConnectionsOverview";
import { appEventBus } from "../../lib/appEventBus";
import type { ConnectionSource } from "../../lib/connectionsOverview";
import { SETTINGS_OPEN_SECTION_EVENT } from "../../lib/settingsNavigation";

function response(payload: unknown, ok = true) {
  return { ok, status: ok ? 200 : 500, json: vi.fn(async () => payload) };
}

// Two small sources so each test says exactly what the server reports.
const MAIL: ConnectionSource = {
  id: "mail", kind: "Gmail", section: "mail", path: "/api/test/mail",
  rows: (payload) => ((payload as { labels: string[] }).labels).map((label) => ({
    id: `mail:${label}`, name: label, kind: "Gmail", status: "connected", line: "Connected. Read-only.", section: "mail",
  })),
};
const TELEGRAM: ConnectionSource = {
  id: "telegram", kind: "Telegram", section: "telegram", path: "/api/test/telegram",
  rows: (payload) => [{
    id: "telegram", name: "Telegram", kind: "Telegram", section: "telegram",
    status: (payload as { paired: boolean }).paired ? "needs_attention" : "not_connected",
    line: (payload as { paired: boolean }).paired ? "Paired. Notices need your OK." : "Not paired.",
  }],
};
const SOURCES = [TELEGRAM, MAIL];

describe("ConnectionsOverview", () => {
  const fetchMock = vi.fn();

  beforeEach(() => vi.stubGlobal("fetch", fetchMock));
  afterEach(() => {
    fetchMock.mockReset();
    vi.unstubAllGlobals();
  });

  function serve(answers: Record<string, () => unknown>) {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const path = Object.keys(answers).find((key) => String(input).endsWith(key));
      if (!path) throw new Error(`unexpected read ${String(input)}`);
      return Promise.resolve(answers[path]());
    });
  }

  it("shows each source as Checking, then one row per connection with a status pill and one action", async () => {
    serve({ "/api/test/telegram": () => response({ paired: true }), "/api/test/mail": () => response({ labels: ["x@example.com", "y@example.com"] }) });
    render(<ConnectionsOverview sources={SOURCES} />);
    const first = within(screen.getByRole("list", { name: "Connections" })).getAllByRole("listitem");
    expect(first).toHaveLength(2);
    first.forEach((item) => expect(item).toHaveTextContent("Checking"));
    await waitFor(() => expect(screen.queryByText("Checking…")).not.toBeInTheDocument());

    const list = await screen.findByRole("list", { name: "Connections" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    // What needs you comes first.
    expect(items[0]).toHaveTextContent("Telegram");
    expect(items[0]).toHaveTextContent("Paired. Notices need your OK.");
    expect(within(items[0]).getByText("Needs attention")).toBeInTheDocument();
    expect(items[1]).toHaveTextContent("x@example.com");
    expect(items[1]).toHaveTextContent("Gmail");
    expect(within(items[1]).getByText("Connected")).toBeInTheDocument();
    items.forEach((item) => expect(within(item).getAllByRole("button")).toHaveLength(1));
    expect(within(items[1]).getByRole("button")).toHaveAccessibleName("Open in Settings: Gmail, x@example.com");
    expect(within(items[1]).getByRole("button")).toHaveTextContent("Open in Settings");
    expect(within(items[0]).getByRole("button")).toHaveAccessibleName("Open in Settings: Telegram");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("opens the row's own card in Settings → Accounts", async () => {
    serve({ "/api/test/telegram": () => response({ paired: false }), "/api/test/mail": () => response({ labels: ["x@example.com"] }) });
    const opened = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, opened);
    try {
      render(<ConnectionsOverview sources={SOURCES} />);
      fireEvent.click(await screen.findByRole("button", { name: "Open in Settings: Gmail, x@example.com" }));
      expect(opened).toHaveBeenLastCalledWith({ section: "mail" });
      fireEvent.click(screen.getByRole("button", { name: "Open in Settings: Telegram" }));
      expect(opened).toHaveBeenLastCalledWith({ section: "telegram" });
    } finally {
      appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, opened);
    }
  });

  it("shows a Couldn't check row for a source that fails, and the others still show", async () => {
    serve({ "/api/test/telegram": () => response({}, false), "/api/test/mail": () => response({ labels: ["x@example.com"] }) });
    render(<ConnectionsOverview sources={SOURCES} />);
    const list = await screen.findByRole("list", { name: "Connections" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("Couldn't check");
    expect(items[0]).toHaveTextContent("Seraph couldn't check Telegram.");
    expect(within(items[0]).getByRole("button")).toHaveAccessibleName("Open in Settings: Telegram");
    expect(items[1]).toHaveTextContent("x@example.com");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("treats a payload a reader can't map as a failed source", async () => {
    serve({ "/api/test/telegram": () => response({ paired: false }), "/api/test/mail": () => response({ nothing: true }) });
    render(<ConnectionsOverview sources={SOURCES} />);
    const list = await screen.findByRole("list", { name: "Connections" });
    expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent("Seraph couldn't check Gmail.");
  });

  it("reads nothing while waiting, then reads each source exactly once when waiting ends", async () => {
    serve({
      "/api/test/telegram": () => response({ paired: true }),
      "/api/test/mail": () => response({ labels: ["x@example.com"] }),
    });
    const onRefresh = vi.fn();
    const { rerender } = render(<ConnectionsOverview sources={SOURCES} onRefresh={onRefresh} waiting />);
    expect(screen.getByRole("heading", { name: "What's connected" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh connections" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(fetchMock).not.toHaveBeenCalled();

    rerender(<ConnectionsOverview sources={SOURCES} onRefresh={onRefresh} waiting={false} />);
    expect(await screen.findByText("x@example.com")).toBeInTheDocument();
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
    const reads = (path: string) => fetchMock.mock.calls.filter(([input]) => String(input).endsWith(path)).length;
    expect(reads("/api/test/telegram")).toBe(1);
    expect(reads("/api/test/mail")).toBe(1);
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });

  it("offers Try again when no source answers, and reads every source again", async () => {
    let healthy = false;
    serve({
      "/api/test/telegram": () => (healthy ? response({ paired: true }) : response({}, false)),
      "/api/test/mail": () => (healthy ? response({ labels: [] }) : response({}, false)),
    });
    render(<ConnectionsOverview sources={SOURCES} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Seraph couldn't check your connections.");
    expect(screen.queryByRole("list")).not.toBeInTheDocument();

    healthy = true;
    const retry = screen.getByRole("button", { name: "Try again" });
    retry.focus();
    fireEvent.click(retry);
    // The alert and its button stay until the new answers land, so focus is not dropped.
    expect(retry).toBeInTheDocument();
    expect(retry).toHaveFocus();
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    // The alert went with its button; focus moves to Refresh instead of the page.
    expect(screen.getByRole("button", { name: "Refresh connections" })).toHaveFocus();
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it("does not move focus when a later Refresh recovers after a Try again that failed again", async () => {
    let healthy = false;
    serve({
      "/api/test/telegram": () => (healthy ? response({ paired: true }) : response({}, false)),
      "/api/test/mail": () => (healthy ? response({ labels: [] }) : response({}, false)),
    });
    render(<ConnectionsOverview sources={SOURCES} />);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    const section = screen.getByRole("heading", { name: "What's connected" }).closest("section");

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
    // Every answer of the retry failed again: the alert stays and nothing is still reading.
    await waitFor(() => expect(section).toHaveAttribute("aria-busy", "false"));
    expect(screen.getByRole("alert")).toBeInTheDocument();

    healthy = true;
    (document.activeElement as HTMLElement | null)?.blur();
    expect(document.activeElement).toBe(document.body);
    fireEvent.click(screen.getByRole("button", { name: "Refresh connections" }));
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh connections" })).not.toHaveFocus();
    expect(document.activeElement).toBe(document.body);
  });

  it("does not move focus when the sources change while a Try again is still reading", async () => {
    let hold = false;
    const held: Array<(value: unknown) => void> = [];
    fetchMock.mockImplementation(() => (hold ? new Promise((resolve) => held.push(resolve)) : Promise.resolve(response({}, false))));
    const view = render(<ConnectionsOverview sources={SOURCES} />);
    expect(await screen.findByRole("alert")).toBeInTheDocument();

    hold = true;
    const retry = screen.getByRole("button", { name: "Try again" });
    retry.focus();
    fireEvent.click(retry);
    expect(held).toHaveLength(2);
    // A different list of sources: the alert goes because of the change, not because the retry recovered.
    view.rerender(<ConnectionsOverview sources={[TELEGRAM]} />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(document.body);
    expect(held).toHaveLength(3);

    await act(async () => {
      held[2](response({ paired: true }));
      await Promise.resolve();
    });
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh connections" })).not.toHaveFocus();
    expect(document.activeElement).toBe(document.body);
  });

  it("shows the empty state, whose one action opens Settings → Accounts, when nothing is connected", async () => {
    serve({ "/api/test/telegram": () => response({ paired: false }), "/api/test/mail": () => response({ labels: [] }) });
    const opened = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, opened);
    try {
      render(<ConnectionsOverview sources={SOURCES} />);
      expect(await screen.findByRole("heading", { name: "Nothing is connected yet" })).toBeInTheDocument();
      expect(screen.queryByRole("list")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Open Settings → Accounts" }));
      expect(opened).toHaveBeenCalledWith({ section: "accounts" });
    } finally {
      appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, opened);
    }
  });

  it("reads again only on Refresh, keeping each row on screen (marked busy) until its new answer lands", async () => {
    let release: (value: unknown) => void = () => {};
    let second = false;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/test/telegram")) return Promise.resolve(response({ paired: false }));
      return second ? new Promise((resolve) => { release = resolve; }) : Promise.resolve(response({ labels: ["x@example.com", "y@example.com"] }));
    });
    const onRefresh = vi.fn();
    render(<ConnectionsOverview sources={SOURCES} onRefresh={onRefresh} />);
    await screen.findByText("y@example.com");
    expect(fetchMock).toHaveBeenCalledTimes(2);

    second = true;
    const action = screen.getByRole("button", { name: "Open in Settings: Gmail, x@example.com" });
    action.focus();
    fireEvent.click(screen.getByRole("button", { name: "Refresh connections" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
    // Both Gmail rows stay, marked busy; nothing collapses to Checking, and the focused action stays mounted.
    expect(screen.getByText("x@example.com").closest("li")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByText("y@example.com").closest("li")).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByText("Checking…")).not.toBeInTheDocument();
    expect(action).toBeInTheDocument();
    expect(action).toHaveFocus();

    await act(async () => { release(response({ labels: ["z@example.com"] })); });
    expect(await screen.findByText("z@example.com")).toBeInTheDocument();
    expect(screen.queryByText("x@example.com")).not.toBeInTheDocument();
    expect(screen.getByText("z@example.com").closest("li")).not.toHaveAttribute("aria-busy");
  });

  it("fills each row as its source answers: a source that never answers leaves only its own row on Checking", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => (String(input).endsWith("/api/test/telegram")
      ? new Promise(() => {})
      : Promise.resolve(response({ labels: ["x@example.com"] }))));
    render(<ConnectionsOverview sources={SOURCES} />);
    const list = screen.getByRole("list", { name: "Connections" });
    const mailRow = await within(list).findByText("x@example.com");
    expect(mailRow.closest("li")).toHaveTextContent("Connected");
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items.filter((item) => item.textContent?.includes("Checking…"))).toHaveLength(1);
    expect(within(list).getByText("Telegram").closest("li")).toHaveTextContent("Checking…");
    // Never decide "nothing is connected" while a row is still checking.
    expect(screen.queryByRole("heading", { name: "Nothing is connected yet" })).not.toBeInTheDocument();
  });

  it("does not show the empty state while a row is still checking", async () => {
    let answer: (value: unknown) => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL) => (String(input).endsWith("/api/test/telegram")
      ? new Promise((resolve) => { answer = resolve; })
      : Promise.resolve(response({ labels: [] }))));
    render(<ConnectionsOverview sources={SOURCES} />);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("heading", { name: "Nothing is connected yet" })).not.toBeInTheDocument();
    expect(screen.getByText("Telegram").closest("li")).toHaveTextContent("Checking…");
    await act(async () => { answer(response({ paired: false })); });
    expect(await screen.findByRole("heading", { name: "Nothing is connected yet" })).toBeInTheDocument();
  });

  it("Refresh is never disabled; it aborts a stuck read, supersedes it and ignores its late answer", async () => {
    const telegramReads: Array<{ resolve: (value: unknown) => void; signal?: AbortSignal | null }> = [];
    const mailReads: Array<(value: unknown) => void> = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => (String(input).endsWith("/api/test/telegram")
      ? new Promise((resolve) => telegramReads.push({ resolve, signal: init?.signal }))
      : new Promise((resolve) => mailReads.push(resolve))));
    render(<ConnectionsOverview sources={SOURCES} />);
    const refreshButton = screen.getByRole("button", { name: "Refresh connections" });
    expect(refreshButton).toBeEnabled();
    expect(refreshButton).not.toHaveAttribute("aria-disabled");
    expect(refreshButton).toHaveTextContent("Refresh");
    await waitFor(() => expect(mailReads).toHaveLength(1));
    await act(async () => { mailReads[0](response({ labels: ["x@example.com"] })); });
    await screen.findByText("x@example.com");
    expect(screen.getByText("Telegram").closest("li")).toHaveTextContent("Checking…");

    fireEvent.click(refreshButton);
    expect(refreshButton).toBeEnabled();
    await waitFor(() => expect(telegramReads).toHaveLength(2));
    expect(telegramReads[0].signal?.aborted).toBe(true);
    expect(telegramReads[1].signal?.aborted).toBe(false);

    // The old Telegram read answers late, then the new Gmail read answers. Gmail's
    // chain is the longer one (it reads a body), so once its new row shows, the
    // late Telegram answer has run its course: a missing request-id guard would
    // have turned Telegram's row into "Couldn't check" by now.
    const late = response({ paired: true });
    await act(async () => {
      telegramReads[0].resolve(late);
      mailReads[1](response({ labels: ["w@example.com"] }));
    });
    expect(await screen.findByText("w@example.com")).toBeInTheDocument();
    expect(late.json).not.toHaveBeenCalled();
    expect(screen.getByText("Telegram").closest("li")).toHaveTextContent("Checking…");
    expect(screen.queryByText(/couldn't check Telegram/)).not.toBeInTheDocument();

    await act(async () => { telegramReads[1].resolve(response({ paired: true })); });
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
  });

  it("still shows the desktop row when every account source fails", async () => {
    serve({ "/api/test/telegram": () => response({}, false), "/api/test/mail": () => response({}, false) });
    render(<ConnectionsOverview sources={SOURCES} desktop={{ status: { connected: true }, failed: false }} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Seraph couldn't check your connections.");
    const items = within(screen.getByRole("list", { name: "Connections" })).getAllByRole("listitem");
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent("Desktop link is live.");
  });

  it("adds the desktop row it is given and opens the desktop card", async () => {
    serve({ "/api/test/telegram": () => response({ paired: false }), "/api/test/mail": () => response({ labels: [] }) });
    const opened = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, opened);
    try {
      render(<ConnectionsOverview sources={SOURCES} desktop={{ status: { connected: true }, failed: false }} />);
      const list = await screen.findByRole("list", { name: "Connections" });
      expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent("Desktop link is live.");
      fireEvent.click(screen.getByRole("button", { name: "Open in Settings: This computer, Desktop app" }));
      expect(opened).toHaveBeenCalledWith({ section: "native" });
    } finally {
      appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, opened);
    }
  });

  it("aborts its reads when it unmounts and never reads a body afterwards", async () => {
    const pending: Array<(value: unknown) => void> = [];
    const bodies: Array<ReturnType<typeof response>> = [];
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise((resolve) => pending.push(resolve));
    });
    const view = render(<ConnectionsOverview sources={SOURCES} />);
    await waitFor(() => expect(pending).toHaveLength(2));
    view.unmount();
    expect(signals.every((signal) => signal.aborted)).toBe(true);

    await act(async () => {
      pending.forEach((resolve) => {
        const body = response({ paired: true, labels: ["x@example.com"] });
        bodies.push(body);
        resolve(body);
      });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(bodies.every((body) => body.json.mock.calls.length === 0)).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("aborts a superseded read, leaves its body unread and shows only the newer answer", async () => {
    const pending: Array<{ resolve: (value: unknown) => void; signal?: AbortSignal | null }> = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => new Promise((resolve) => pending.push({ resolve, signal: init?.signal })));
    const view = render(<ConnectionsOverview sources={[MAIL]} />);
    await waitFor(() => expect(pending).toHaveLength(1));
    // New sources start a new read, which supersedes the first.
    view.rerender(<ConnectionsOverview sources={[TELEGRAM]} />);
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(pending[0].signal?.aborted).toBe(true);

    const stale = response({ labels: ["old@example.com"] });
    await act(async () => {
      pending[0].resolve(stale);
      pending[1].resolve(response({ paired: true }));
      await Promise.resolve();
    });
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
    expect(stale.json).not.toHaveBeenCalled();
    expect(screen.queryByText("old@example.com")).not.toBeInTheDocument();
  });
});
