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
    const calm = await screen.findByRole("article", { name: "Nothing needs you" });
    expect(calm).toHaveTextContent("Nothing needs you right now");
    for (const name of SECTION_NAMES) expect(screen.queryByRole("article", { name })).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Available cockpit controls" })).not.toBeInTheDocument();
    // One setup control, inside the calm state; it opens and closes the existing setup.
    expect(screen.getAllByRole("button", { name: "Get your first result" })).toHaveLength(1);
    fireEvent.click(within(calm).getByRole("button", { name: "Get your first result" }));
    expect(screen.getByRole("region", { name: "First-result setup" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Hide first-result setup" }));
    expect(screen.queryByRole("region", { name: "First-result setup" })).not.toBeInTheDocument();
  });

  it.each(["degraded", "blocked"] as const)("never says nothing needs you while a source is %s", async (state) => {
    const snapshot = emptySnapshot();
    snapshot.approvals = { items: [], state, source_as_of: null };
    fetch.mockResolvedValue(response(snapshot));
    render(<CockpitHome onOpenSection={vi.fn()} />);
    const approvals = await screen.findByRole("article", { name: "Pending approvals" });
    expect(approvals).toHaveTextContent(`Metadata ${state}`);
    expect(approvals).toHaveTextContent("absence of rows does not confirm empty work");
    expect(approvals).not.toHaveTextContent("Nothing waiting");
    expect(screen.queryByRole("article", { name: "Nothing needs you" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Nothing needs you/)).not.toBeInTheDocument();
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
    expect(within(approvals).getAllByText(/Nothing waiting/)).toHaveLength(1);
    expect(approvals).not.toHaveTextContent("absence of rows");
    expect(screen.queryByRole("article", { name: "Nothing needs you" })).not.toBeInTheDocument();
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
    expect(screen.queryByRole("article", { name: "Nothing needs you" })).not.toBeInTheDocument();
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
    expect(screen.queryByRole("article", { name: "Nothing needs you" })).not.toBeInTheDocument();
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
    expect(screen.queryByRole("article", { name: "Nothing needs you" })).not.toBeInTheDocument();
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
