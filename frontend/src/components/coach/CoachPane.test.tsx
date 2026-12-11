import "@testing-library/jest-dom/vitest";

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { CoachJournalService, CoachRecordView, CoachTrashItem, CoachTrashSnapshot } from "../../lib/coachJournal";
import { isCoachActive } from "../../lib/coachJournal";
import { CoachPane } from "./CoachPane";

const kept: CoachRecordView = {
  revision: 3,
  record: {
    id: "principle1", title: "Test assumptions", confirmed: 1, type: "principle", status: "active",
    data: '{"then":"Ask for evidence"}', thread_id: null, due_at: null, created_at: 1700000000000, updated_at: 1700000000000,
  },
};
const draft: CoachRecordView = {
  revision: 5,
  record: { ...kept.record, id: "draft1", title: "A private draft", confirmed: 0 },
};
const item: CoachTrashItem = {
  collection: "records", document: draft.record, revision: 6, deleted_at: 1700001000000,
};
const snapshot: CoachTrashSnapshot = {
  items: [item], total: 1, confirmation_digest: "a".repeat(64),
};

function serviceFixture() {
  let trash: CoachTrashSnapshot = { items: [], total: 0, confirmation_digest: "b".repeat(64) };
  const service = {
    records: vi.fn<CoachJournalService["records"]>(async (_, __, drafts) => drafts ? [draft] : [kept]),
    search: vi.fn<CoachJournalService["search"]>(async () => [kept.record]),
    record: vi.fn<CoachJournalService["record"]>(async (id) => id === draft.record.id ? draft : kept),
    save: vi.fn<CoachJournalService["save"]>(async () => kept),
    keep: vi.fn<CoachJournalService["keep"]>(async () => ({ ...draft.record, confirmed: 1 })),
    outcome: vi.fn<CoachJournalService["outcome"]>(async () => undefined),
    trash: vi.fn<CoachJournalService["trash"]>(async () => trash),
    move: vi.fn<CoachJournalService["move"]>(async () => { trash = snapshot; return item; }),
    restore: vi.fn<CoachJournalService["restore"]>(async () => { trash = { ...trash, items: [], total: 0 }; return draft.record; }),
    delete: vi.fn<CoachJournalService["delete"]>(async () => ({ deleted: true })),
    empty: vi.fn<CoachJournalService["empty"]>(async () => ({ deleted_count: 1 })),
    threads: vi.fn<CoachJournalService["threads"]>(async () => []),
    thread: vi.fn<CoachJournalService["thread"]>(),
    activity: vi.fn<CoachJournalService["activity"]>(async () => []),
    rhythm: vi.fn<CoachJournalService["rhythm"]>(async () => ({
      rules: { quiet_room: { per: "day", times: null } }, started: null, since: {}, rest_days: [],
    })),
    done: vi.fn<CoachJournalService["done"]>(async () => ({ exercise: "quiet_room", day: "2026-12-11", record_id: null })),
  };
  return { service, setTrash: (next: CoachTrashSnapshot) => { trash = next; } };
}

async function click(name: string) {
  await act(async () => { fireEvent.click(screen.getByRole("button", { name, exact: true })); });
}

describe("CoachPane", () => {
  beforeEach(() => window.localStorage.clear());

  it("uses only an active Cordis receipt and never requests data when disabled", async () => {
    const { service } = serviceFixture();
    expect(isCoachActive({ seams: [{ domain: "seraph.coach.v1", owner_kind: "legacy", state: "active" }] })).toBe(false);
    expect(isCoachActive({ seams: [{ domain: "seraph.coach.v1", owner_kind: "cordis", state: "off" }] })).toBe(false);
    expect(isCoachActive({ seams: [{ domain: "seraph.coach.v1", owner_kind: "cordis", state: "active" }] })).toBe(true);
    await act(async () => { render(<CoachPane active={false} ownerKey="private" service={service} />); });
    expect(screen.queryByRole("region", { name: "Coach" })).toBeNull();
    expect(Object.values(service).flatMap(method => method.mock.calls)).toHaveLength(0);
  });

  it("finds journal records, edits the current revision, and records a principle outcome", async () => {
    const { service } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} />); });
    fireEvent.keyDown(screen.getByRole("region", { name: "Coach" }), { key: "/" });
    expect(screen.getByRole("searchbox")).toHaveFocus();
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "evidence" } });
    await click("Search");
    expect(service.search).toHaveBeenCalledWith("evidence", expect.any(AbortSignal));
    await click("Test assumptions Principles");
    await click("Edit");
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), { target: { value: "Ask for evidence" } });
    await click("Save changes");
    expect(service.save).toHaveBeenCalledWith(kept, "Ask for evidence", "active", { then: "Ask for evidence" }, null, expect.any(AbortSignal));
    await click("It helped");
    expect(service.outcome).toHaveBeenCalledWith("principle1", true, expect.any(AbortSignal));
  });

  it("discards without confirmation and supports keyboard undo by the returned Trash revision", async () => {
    const { service } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" recordId={draft.record.id} service={service} />); });
    await click("Discard");
    expect(service.move).toHaveBeenCalledWith("records", draft.record.id, expect.any(AbortSignal), true);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    await act(async () => { fireEvent.keyDown(screen.getByRole("region", { name: "Coach" }), { key: "z", metaKey: true }); });
    expect(service.restore).toHaveBeenCalledWith(item, expect.any(AbortSignal));
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("uses the displayed revision for Keep and only asks before permanent deletion", async () => {
    const { service, setTrash } = serviceFixture();
    setTrash(snapshot);
    await act(async () => { render(<CoachPane active ownerKey="private" recordId={draft.record.id} service={service} />); });
    await act(async () => { fireEvent.keyDown(screen.getByRole("region", { name: "Coach" }), { key: "Enter", metaKey: true }); });
    expect(service.keep).toHaveBeenCalledWith(draft, expect.any(AbortSignal));
    await click("Trash");
    await click("Delete forever");
    const dialog = screen.getByRole("alertdialog");
    expect(service.delete).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(within(dialog).getByRole("button", { name: "Delete forever" })); });
    expect(service.delete).toHaveBeenCalledWith(item, expect.any(AbortSignal));
    await click("Empty Trash");
    await act(async () => { fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Empty Trash" })); });
    expect(service.empty).toHaveBeenCalledWith(snapshot.confirmation_digest, expect.any(AbortSignal));
  });

  it("shows a real seven-day grid and records an exercise through the journal", async () => {
    const { service } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} />); });
    await click("Where you are");
    expect(screen.getByRole("table").querySelectorAll("th[scope=col]")).toHaveLength(8);
    const quietRoom = screen.getByText("Quiet room", { selector: "strong" }).closest("li")!;
    await act(async () => { fireEvent.click(within(quietRoom).getByRole("button", { name: "I did it" })); });
    expect(service.done).toHaveBeenCalledWith("quiet_room", expect.any(AbortSignal));
  });

  it("stores only a day and opaque record reference when tomorrow's reminders are hidden", async () => {
    const { service } = serviceFixture();
    const mount = async () => {
      let result: ReturnType<typeof render> | undefined;
      await act(async () => { result = render(<CoachPane active ownerKey="private" service={service} />); });
      return result!;
    };
    const first = await mount();
    const row = screen.getByText(draft.record.title).closest("li")!;
    await act(async () => { fireEvent.click(within(row).getByRole("button", { name: "Hide until tomorrow" })); });
    expect(screen.queryByText(draft.record.title)).toBeNull();
    expect(window.localStorage.getItem("seraph.coach.snooze.private")).toMatch(/draft:draft1/);
    expect(window.localStorage.getItem("seraph.coach.snooze.private")).not.toContain(draft.record.title);
    first.unmount();
    await mount();
    expect(screen.queryByText(draft.record.title)).toBeNull();
  });
});

it("shows only the server-stored evidence attached to an assistant reply", async () => {
  const { service } = serviceFixture();
  const thread = { id: "thread1", title: "Work reflection", about_record: null };
  service.threads.mockResolvedValue([thread]);
  service.thread.mockResolvedValue({
    ...thread,
    messages: JSON.stringify([
      { id: "user", role: "user", parts: [{ type: "text", text: "Weekly review" }] },
      { id: "reply", role: "assistant", parts: [{ type: "text", text: "What got in the way?" }] },
      { id: "imported", role: "assistant", parts: [{ type: "text", text: "An imported message" }, { type: "coach-work-evidence" }] },
    ]),
    work_evidence: {
      reply: { purpose: "reflection", sources: [
        { source: "work", observed_at: null, facts: [{ label: "Work runs stuck", count: 2 }] },
      ] },
    },
  });
  render(<CoachPane active ownerKey="operator" sessionKey="session" timeZone="UTC" service={service} />);
  fireEvent.click(screen.getByRole("button", { name: "Conversations" }));
  fireEvent.click(await screen.findByRole("button", { name: "Work reflection" }));
  const detail = await screen.findByText("Work evidence for reflection");
  fireEvent.click(detail);
  expect(screen.getAllByText("Work evidence for reflection")).toHaveLength(1);
  expect(screen.getByText("Work board")).toBeInTheDocument();
  expect(screen.getByText("Work runs stuck · 2")).toBeInTheDocument();
});
