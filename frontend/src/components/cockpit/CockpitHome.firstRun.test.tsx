import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CockpitHome } from "./CockpitHome";
import { homeFixture } from "../../lib/homeContinuation.fixture";
import { homeSections, type HomeContinuation } from "../../lib/homeContinuation";

// Home's first-run and everyday presentation (#1368). The truth rules are in
// CockpitHome.test.tsx; these tests cover what the operator reads.

vi.mock("./FirstResultSetup", () => ({ FirstResultSetup: () => <section aria-label="First-result setup">setup</section> }));

const SECTION_NAMES = ["Next steps", "Pending approvals", "Recovery and Unknown work", "Active goals", "Programme progress", "Prepared results"];

function response(payload: unknown, status = 200, cursor?: string) { return new Response(JSON.stringify(payload), { status, headers: cursor ? { "X-Continuation-Cursor": cursor } : {} }); }
function emptySnapshot(): HomeContinuation {
  const snapshot = homeFixture();
  for (const key of homeSections) snapshot[key] = { items: [], state: "empty", source_as_of: null };
  return snapshot;
}

describe("Home first run and everyday copy", () => {
  const fetch = vi.fn();
  beforeEach(() => { fetch.mockReset(); vi.stubGlobal("fetch", fetch); });
  afterEach(() => vi.unstubAllGlobals());

  it("shows one calm state with the first-result action when every section is confirmed empty", async () => {
    fetch.mockResolvedValue(response(emptySnapshot()));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    const calm = await screen.findByRole("article", { name: "Nothing waiting" });
    expect(calm).toHaveTextContent("Nothing was waiting when Home updated");
    // The time Home updated is inside the calm card, so the claim is scoped to it.
    expect(calm.querySelector("time")).toHaveAttribute("datetime", snapshotTime());
    for (const name of SECTION_NAMES) expect(screen.queryByRole("article", { name })).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Available cockpit controls" })).not.toBeInTheDocument();
    // One setup control, inside the calm state; it opens and closes the existing setup.
    expect(screen.getAllByRole("button", { name: "Get your first result" })).toHaveLength(1);
    const toggle = within(calm).getByRole("button", { name: "Get your first result" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(screen.getByRole("region", { name: "First-result setup" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Hide first-result setup" })).toHaveAttribute("aria-expanded", "true");
    // Focus moves into the setup it opened.
    expect(document.activeElement).toBe(document.getElementById("cockpit-home-first-result-setup"));
    expect(document.activeElement).toContainElement(screen.getByRole("region", { name: "First-result setup" }));
    fireEvent.click(screen.getByRole("button", { name: "Hide first-result setup" }));
    expect(screen.queryByRole("region", { name: "First-result setup" })).not.toBeInTheDocument();
  });

  it("drops the calm state when the shell learns of a pending approval, and reads Home again", async () => {
    fetch.mockResolvedValue(response(emptySnapshot()));
    const openApprovals = vi.fn();
    const props = { onOpenSection: vi.fn(), onOpenApprovals: openApprovals };
    const view = render(<CockpitHome {...props} shellPendingApprovals={0} />);
    await screen.findByRole("article", { name: "Nothing waiting" });
    expect(fetch).toHaveBeenCalledTimes(1);
    // The "Needs you" rail now shows one approval; Home's snapshot predates it.
    view.rerender(<CockpitHome {...props} shellPendingApprovals={1} />);
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    const approvals = screen.getByRole("article", { name: "Pending approvals" });
    expect(approvals).toHaveTextContent("The Needs you list shows approvals this snapshot doesn't");
    expect(approvals).not.toHaveTextContent("Nothing waiting");
    fireEvent.click(within(approvals).getByRole("button", { name: "Open approvals" }));
    expect(openApprovals).toHaveBeenCalledTimes(1);
    // The change in the shell's list (not a timer) triggers a new read.
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    expect(String(fetch.mock.calls[1][0])).not.toContain("cursor=");
  });

  it("reads Home again on every return, so an earlier calm state does not stay", async () => {
    fetch.mockResolvedValueOnce(response(emptySnapshot()));
    const props = { onOpenSection: vi.fn() };
    const view = render(<CockpitHome {...props} />);
    await screen.findByRole("article", { name: "Nothing waiting" });
    view.rerender(<CockpitHome {...props} active={false} />);
    // Work arrived while another section was shown.
    fetch.mockResolvedValueOnce(response(homeFixture()));
    view.rerender(<CockpitHome {...props} active />);
    await screen.findByText(/Task task-1 · todo/);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    // Leaving and returning again reads again: not only the first return.
    view.rerender(<CockpitHome {...props} active={false} />);
    fetch.mockResolvedValueOnce(response(homeFixture()));
    view.rerender(<CockpitHome {...props} active />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
  });

  it("keeps a later page the operator paged to when Home is shown again", async () => {
    fetch.mockResolvedValueOnce(response(homeFixture(), 200, "page-two"));
    const props = { onOpenSection: vi.fn() };
    const view = render(<CockpitHome {...props} />);
    await screen.findByText(/Task task-1 · todo/);
    fetch.mockResolvedValueOnce(response(emptySnapshot()));
    fireEvent.click(screen.getByRole("button", { name: "Next Home page" }));
    await waitFor(() => expect(screen.queryByText(/Task task-1 · todo/)).not.toBeInTheDocument());
    view.rerender(<CockpitHome {...props} active={false} />);
    view.rerender(<CockpitHome {...props} active />);
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("article", { name: "Next steps" })).toHaveTextContent("Nothing on this page");
  });

  it("never moves focus out of an outside input when an approval arrives and Home reads again", async () => {
    const snapshot = homeFixture();
    snapshot.approvals = { items: [], state: "empty", source_as_of: null };
    fetch.mockImplementation(async () => response(snapshot));
    const focused = vi.fn();
    const props = { onOpenSection: vi.fn(), focusAttentionId: "task_next_action:task-1:1", onAttentionFocused: focused };
    const outside = document.createElement("input"); outside.setAttribute("aria-label", "Message Seraph"); document.body.appendChild(outside);
    try {
      const view = render(<CockpitHome {...props} shellPendingApprovals={0} />);
      // The explicit request is honoured once, and reported as used.
      await waitFor(() => expect(screen.getByRole("button", { name: /Task task-1.*Inspect task/ })).toHaveFocus());
      expect(focused).toHaveBeenCalledTimes(1);
      // The operator starts typing in the chat dock.
      outside.focus();
      view.rerender(<CockpitHome {...props} shellPendingApprovals={1} />);
      await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
      await screen.findByText("The Needs you list shows approvals this snapshot doesn't");
      expect(outside).toHaveFocus();
      expect(focused).toHaveBeenCalledTimes(1);
    } finally { outside.remove(); }
  });

  it("does not move focus on a background re-read even when nothing else holds focus", async () => {
    const snapshot = homeFixture();
    snapshot.approvals = { items: [], state: "empty", source_as_of: null };
    fetch.mockImplementation(async () => response(snapshot));
    const props = { onOpenSection: vi.fn(), focusAttentionId: "task_next_action:task-1:1" };
    const view = render(<CockpitHome {...props} shellPendingApprovals={0} />);
    const row = await screen.findByRole("button", { name: /Task task-1.*Inspect task/ });
    await waitFor(() => expect(row).toHaveFocus());
    (document.activeElement as HTMLElement).blur();
    expect(document.activeElement).toBe(document.body);
    view.rerender(<CockpitHome {...props} shellPendingApprovals={1} />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    await screen.findByText("The Needs you list shows approvals this snapshot doesn't");
    expect(document.activeElement).toBe(document.body);
  });

  it("does not take focus from an outside input when the operator returns to Home", async () => {
    fetch.mockImplementation(async () => response(homeFixture()));
    const props = { onOpenSection: vi.fn(), focusAttentionId: "task_next_action:task-1:1" };
    const outside = document.createElement("input"); document.body.appendChild(outside);
    try {
      const view = render(<CockpitHome {...props} active={false} />);
      outside.focus();
      view.rerender(<CockpitHome {...props} active />);
      await screen.findByText(/Task task-1 · todo/);
      await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
      expect(outside).toHaveFocus();
    } finally { outside.remove(); }
  });

  it("does not re-read a later page when an approval arrives, so an expired continuation never surfaces as an error", async () => {
    fetch.mockResolvedValueOnce(response(homeFixture(), 200, "page-two"));
    const props = { onOpenSection: vi.fn() };
    const view = render(<CockpitHome {...props} shellPendingApprovals={0} />);
    await screen.findByText(/Task task-1 · todo/);
    fetch.mockResolvedValueOnce(response(emptySnapshot()));
    fireEvent.click(screen.getByRole("button", { name: "Next Home page" }));
    await waitFor(() => expect(screen.queryByText(/Task task-1 · todo/)).not.toBeInTheDocument());
    // Were Home to re-read page two now, its continuation would have expired.
    fetch.mockResolvedValue(response({ detail: { code: "continuation_expired" } }, 409));
    view.rerender(<CockpitHome {...props} shellPendingApprovals={1} />);
    await screen.findByText("The Needs you list shows approvals this snapshot doesn't");
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("button", { name: "Restart Home snapshot" })).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("re-reads the first page when an approval arrives there", async () => {
    fetch.mockImplementation(async () => response(emptySnapshot()));
    const props = { onOpenSection: vi.fn() };
    const view = render(<CockpitHome {...props} shellPendingApprovals={0} />);
    await screen.findByRole("article", { name: "Nothing waiting" });
    view.rerender(<CockpitHome {...props} shellPendingApprovals={1} />);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    expect(String(fetch.mock.calls[1][0])).not.toContain("cursor=");
  });

  it.each(["degraded", "blocked"] as const)("never says nothing needs you while a source is %s", async (state) => {
    const snapshot = emptySnapshot();
    snapshot.approvals = { items: [], state, source_as_of: null };
    // The section cards render before the first read lands, so finding a card
    // does not mean Home has loaded: on a slow runner the assertions used to
    // read the loading cards ("Metadata unavailable"). Hold the response, check
    // the loading state, then deliver it and wait for Home to finish reading.
    let deliver!: (value: Response) => void;
    fetch.mockReturnValueOnce(new Promise<Response>(resolve => { deliver = resolve; }));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    const home = screen.getByTestId("cockpit-home");
    expect(home).toHaveAttribute("aria-busy", "true");
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    deliver(response(snapshot));
    await waitFor(() => expect(home).toHaveAttribute("aria-busy", "false"));
    expect(fetch).toHaveBeenCalledTimes(1);
    const approvals = screen.getByRole("article", { name: "Pending approvals" });
    expect(approvals).toHaveTextContent(`Metadata ${state}`);
    expect(approvals).toHaveTextContent("absence of rows does not confirm empty work");
    expect(approvals).not.toHaveTextContent("Nothing waiting");
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Nothing was waiting/)).not.toBeInTheDocument();
  });

  it("keeps the section cards when there is work, says an empty section once, and drops the duplicate shortcuts", async () => {
    const snapshot = homeFixture();
    snapshot.approvals = { items: [], state: "empty", source_as_of: null };
    fetch.mockResolvedValue(response(snapshot));
    const openSection = vi.fn();
    render(<CockpitHome onOpenSection={openSection} />);
    await screen.findByText(/Task task-1 · todo/);
    for (const name of SECTION_NAMES) expect(screen.getByRole("article", { name })).toBeInTheDocument();
    const approvals = screen.getByRole("article", { name: "Pending approvals" });
    expect(within(approvals).getAllByText("Nothing waiting at last update")).toHaveLength(1);
    expect(approvals).not.toHaveTextContent("absence of rows");
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    // The section rail lists the sections; Home no longer repeats them when it loaded.
    expect(screen.queryByRole("navigation", { name: "Available cockpit controls" })).not.toBeInTheDocument();
    for (const name of ["Open Work", "Open Goals", "Open Library", "Open Connections", "Open Reports"]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    // One onward link stays where it carries information: programme digests are read in the Inbox.
    const programmes = screen.getByRole("article", { name: "Programme progress" });
    expect(screen.getAllByRole("button", { name: "Open Inbox" })).toHaveLength(1);
    fireEvent.click(within(programmes).getByRole("button", { name: "Open Inbox" }));
    expect(openSection).toHaveBeenCalledWith("inbox");
    expect(screen.getAllByRole("button", { name: "Get your first result" })).toHaveLength(1);
  });

  it("does not claim nothing needs you while more Home pages exist", async () => {
    fetch.mockResolvedValue(response(emptySnapshot(), 200, "more-cursor"));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    await screen.findByRole("button", { name: "Next Home page" });
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    // Other pages may hold rows for this section, so it claims only this page.
    expect(screen.getByRole("article", { name: "Next steps" })).toHaveTextContent("Nothing on this page");
    expect(screen.getByRole("article", { name: "Next steps" })).not.toHaveTextContent("Nothing waiting");
  });

  it("does not claim nothing needs you on an empty later page", async () => {
    fetch.mockResolvedValueOnce(response(homeFixture(), 200, "page-two"));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    await screen.findByText(/Task task-1 · todo/);
    fetch.mockResolvedValueOnce(response(emptySnapshot()));
    fireEvent.click(screen.getByRole("button", { name: "Next Home page" }));
    await waitFor(() => expect(screen.queryByText(/Task task-1 · todo/)).not.toBeInTheDocument());
    expect(String(fetch.mock.calls[1][0])).toContain("cursor=page-two");
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
    for (const name of SECTION_NAMES) expect(screen.getByRole("article", { name })).toHaveTextContent("Nothing on this page");
    expect(screen.queryByText(/Nothing waiting/)).not.toBeInTheDocument();
  });

  it("offers no Inbox link from an empty programme section", async () => {
    const snapshot = homeFixture();
    snapshot.programme_status = { items: [], state: "empty", source_as_of: null };
    fetch.mockResolvedValue(response(snapshot));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    await screen.findByText(/Task task-1 · todo/);
    expect(screen.queryByRole("button", { name: "Open Inbox" })).not.toBeInTheDocument();
  });

  it("offers every section as a way onward when Home could not load at all", async () => {
    fetch.mockResolvedValue(response({ detail: { code: "home_unavailable" } }, 503));
    const openSection = vi.fn();
    render(<CockpitHome onOpenSection={openSection} />);
    const shortcuts = await screen.findByRole("navigation", { name: "Available cockpit controls" });
    for (const [label, section] of [["Open Inbox", "inbox"], ["Open Work", "work"], ["Open Goals", "goals"], ["Open Library", "library"], ["Open Connections", "connections"], ["Open Reports", "reports"]]) {
      fireEvent.click(within(shortcuts).getByRole("button", { name: label }));
      expect(openSection).toHaveBeenLastCalledWith(section);
    }
    expect(screen.queryByRole("article", { name: "Nothing waiting" })).not.toBeInTheDocument();
  });

  it("leads with when Home was updated and keeps the recheck note under About this snapshot", async () => {
    fetch.mockResolvedValue(response(homeFixture()));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    await screen.findByText(/Task task-1 · todo/);
    const line = document.querySelector<HTMLElement>(".cockpit-home-snapshot")!;
    expect(line).toHaveTextContent(/^Updated /);
    expect(line.querySelector("time")).toHaveAttribute("datetime", snapshotTime());
    expect(line).not.toHaveTextContent(/Inspectors|ownership/);
    expect(screen.getByText(/Opening a row rechecks current ownership and permissions/).closest("details")).not.toBeNull();
  });
});

function snapshotTime() { return homeFixture().as_of; }
