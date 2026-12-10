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

  it("says it is checking, then lists one row per connection with a status pill and one action", async () => {
    serve({ "/api/test/telegram": () => response({ paired: true }), "/api/test/mail": () => response({ labels: ["x@example.com", "y@example.com"] }) });
    render(<ConnectionsOverview sources={SOURCES} />);
    expect(screen.getByRole("status")).toHaveTextContent("Checking your connections…");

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
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("list", { name: "Connections" })).toHaveTextContent("Paired. Notices need your OK.");
    expect(fetchMock).toHaveBeenCalledTimes(4);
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

  it("reads again only on Refresh, keeping the list on screen meanwhile, and calls onRefresh", async () => {
    let labels = ["x@example.com"];
    serve({ "/api/test/telegram": () => response({ paired: false }), "/api/test/mail": () => response({ labels }) });
    const onRefresh = vi.fn();
    render(<ConnectionsOverview sources={SOURCES} onRefresh={onRefresh} />);
    await screen.findByText("x@example.com");
    expect(fetchMock).toHaveBeenCalledTimes(2);

    labels = ["z@example.com"];
    fireEvent.click(screen.getByRole("button", { name: "Refresh connections" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("z@example.com")).toBeInTheDocument();
    expect(screen.queryByText("x@example.com")).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(4);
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
