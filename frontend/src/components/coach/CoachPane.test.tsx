import "@testing-library/jest-dom/vitest";

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { type CoachConversationService, type CoachJournalService } from "../../lib/coachClient";
import type { CoachRecordView, CoachTrashItem, CoachTrashSnapshot } from "../../lib/coachContracts";
import { isCoachActive } from "../../lib/coachRuntime";
import { useCoachDockStore } from "../../stores/coachDockStore";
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
    logPain: vi.fn<CoachJournalService["logPain"]>(async () => kept),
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
    done: vi.fn<CoachJournalService["done"]>(async () => ({ id: "activity1", exercise: "quiet_room", day: "2026-12-11", at: 1700000000000, record_id: null, thread_id: null })),
  };
  const conversation = {
    status: vi.fn<CoachConversationService["status"]>(async () => ({ available: false, reason: "coach_near_attestation_required", privacy: "unverified" })),
    send: vi.fn<CoachConversationService["send"]>(),
    confirm: vi.fn<CoachConversationService["confirm"]>(),
  };
  return { service, conversation, setTrash: (next: CoachTrashSnapshot) => { trash = next; } };
}

async function click(name: string) {
  await act(async () => { fireEvent.click(screen.getByRole("button", { name })); });
}

describe("CoachPane", () => {
  beforeEach(() => {
    window.localStorage.clear();
    useCoachDockStore.getState().reset();
  });

  it("uses only an active Cordis receipt and never requests data when disabled", async () => {
    const { service, conversation } = serviceFixture();
    expect(isCoachActive({ seams: [{ domain: "seraph.coach.v1", owner_kind: "legacy", state: "active" }] })).toBe(false);
    expect(isCoachActive({ seams: [{ domain: "seraph.coach.v1", owner_kind: "cordis", state: "off" }] })).toBe(false);
    expect(isCoachActive({ seams: [{ domain: "seraph.coach.v1", owner_kind: "cordis", state: "active" }] })).toBe(true);
    await act(async () => { render(<CoachPane active={false} ownerKey="private" service={service} conversation={conversation} />); });
    expect(screen.queryByRole("region", { name: "Coach" })).toBeNull();
    for (const method of Object.values(service)) expect(method).not.toHaveBeenCalled();
    expect(conversation.status).not.toHaveBeenCalled();
  });

  it("finds journal records, edits the current revision, and records a principle outcome", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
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
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" recordId={draft.record.id} service={service} conversation={conversation} />); });
    await click("Discard");
    expect(service.move).toHaveBeenCalledWith("records", draft.record.id, expect.any(AbortSignal), true);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    await act(async () => { fireEvent.keyDown(screen.getByRole("region", { name: "Coach" }), { key: "z", metaKey: true }); });
    expect(service.restore).toHaveBeenCalledWith(item, expect.any(AbortSignal));
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("uses the displayed revision for Keep and only asks before permanent deletion", async () => {
    const { service, conversation, setTrash } = serviceFixture();
    setTrash(snapshot);
    await act(async () => { render(<CoachPane active ownerKey="private" recordId={draft.record.id} service={service} conversation={conversation} />); });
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
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    await click("Where you are");
    expect(screen.getByRole("table").querySelectorAll("th[scope=col]")).toHaveLength(8);
    const quietRoom = screen.getByText("Quiet room", { selector: "strong" }).closest("li")!;
    await act(async () => { fireEvent.click(within(quietRoom).getByRole("button", { name: "I did it" })); });
    expect(service.done).toHaveBeenCalledWith("quiet_room", expect.any(AbortSignal));
  });

  it("stores only a day and opaque record reference when tomorrow's reminders are hidden", async () => {
    const { service, conversation } = serviceFixture();
    const mount = async () => {
      let result: ReturnType<typeof render> | undefined;
      await act(async () => { result = render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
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

  it("retires CoachComposer and hands off Home, Weekly review, and Conversations to the Coach dock", async () => {
    const { service, conversation } = serviceFixture();
    const onOpenChatDock = vi.fn();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    service.threads.mockResolvedValue([
      { id: "thread1", title: "Private Coach thread", about_record: null, mode: null, created_at: 1700000000000, updated_at: 1700000000000 },
    ]);

    await act(async () => {
      render(
        <CoachPane
          active
          ownerKey="private"
          service={service}
          conversation={conversation}
          onOpenChatDock={onOpenChatDock}
        />,
      );
    });

    expect(screen.queryByRole("textbox", { name: "Message Coach" })).toBeNull();
    expect(screen.getByRole("region", { name: "Coach in Chat" })).toBeVisible();
    expect(screen.getByText("Your model server")).toBeVisible();

    await click("Open Coach in Chat");
    expect(useCoachDockStore.getState().chatMode).toBe("coach");
    expect(onOpenChatDock).toHaveBeenCalledTimes(1);

    await click("Weekly review");
    expect(useCoachDockStore.getState().cue).toMatchObject({ text: "Let’s do my weekly review." });
    expect(onOpenChatDock).toHaveBeenCalledTimes(2);

    await click("Conversations");
    expect(screen.queryByRole("textbox", { name: "Message Coach" })).toBeNull();
    await click("Private Coach thread");
    expect(useCoachDockStore.getState().chatMode).toBe("coach");
    expect(useCoachDockStore.getState().activeThreadId).toBe("thread1");
    expect(onOpenChatDock).toHaveBeenCalledTimes(3);

    await click("Move to Trash");
    expect(service.move).toHaveBeenCalledWith("threads", "thread1", expect.any(AbortSignal), false);
    expect(useCoachDockStore.getState().activeThreadId).toBeNull();
  });

  it("supports quick offline Log pain from Home while Coach conversation is unavailable", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    expect(screen.getByText("The sealed model needs verification before Coach can send messages.")).toBeVisible();
    await click("Log pain");
    fireEvent.change(screen.getByRole("combobox", { name: "Intensity" }), { target: { value: "9" } });
    fireEvent.change(screen.getByRole("textbox", { name: "What happened?" }), { target: { value: "I rushed a decision." } });
    await click("Save pain");
    expect(service.logPain).toHaveBeenCalledWith("I rushed a decision.", 9, expect.any(Number), expect.any(AbortSignal));
    expect(conversation.send).not.toHaveBeenCalled();
  });

  it("uses Esc to step back one level at a time: dialog, record, search (#1475)", async () => {
    const { service, conversation, setTrash } = serviceFixture();
    setTrash(snapshot);
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    const pane = screen.getByRole("region", { name: "Coach" });

    await click("Trash");
    await click("Delete forever");
    expect(screen.getByRole("alertdialog")).toBeVisible();
    fireEvent.keyDown(pane, { key: "Escape" });
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(service.delete).not.toHaveBeenCalled();

    await click("Journal");
    await click("Test assumptions Principles");
    expect(screen.getByRole("button", { name: "Edit" })).toBeVisible();
    await act(async () => { fireEvent.keyDown(pane, { key: "Escape" }); });
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "evidence" } });
    await click("Search");
    expect(service.search).toHaveBeenCalledTimes(1);
    await act(async () => { fireEvent.keyDown(screen.getByRole("searchbox"), { key: "Escape" }); });
    expect(screen.getByRole("searchbox")).toHaveValue("");
    expect(screen.getByRole("region", { name: "Coach" })).toBeVisible();
  });

  it("hands off a record conversation cue with exact displayed revision to the Coach dock", async () => {
    const { service, conversation } = serviceFixture();
    const onOpenChatDock = vi.fn();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    await act(async () => {
      render(
        <CoachPane
          active
          ownerKey="private"
          recordId={kept.record.id}
          service={service}
          conversation={conversation}
          onOpenChatDock={onOpenChatDock}
        />,
      );
    });
    expect(screen.getByText("Your model server")).toBeVisible();
    await click("Start a conversation");
    expect(useCoachDockStore.getState()).toMatchObject({
      chatMode: "coach",
      activeThreadId: null,
      cue: {
        text: "Help me think through this journal entry.",
        about: { id: kept.record.id, revision: kept.revision, title: kept.record.title },
      },
    });
    expect(onOpenChatDock).toHaveBeenCalledOnce();
  });

  it("reloads Coach journal reads when coachDockStore.journalVersion increments", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    const initialCalls = service.records.mock.calls.length;
    await act(async () => {
      useCoachDockStore.getState().bumpJournalVersion();
    });
    expect(service.records.mock.calls.length).toBeGreaterThan(initialCalls);
  });
});
