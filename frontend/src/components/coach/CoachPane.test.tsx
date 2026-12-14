import "@testing-library/jest-dom/vitest";

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CoachRequestError, type CoachConversationService, type CoachJournalService } from "../../lib/coachClient";
import type { CoachRecordView, CoachTrashItem, CoachTrashSnapshot } from "../../lib/coachContracts";
import { isCoachActive } from "../../lib/coachRuntime";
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
  beforeEach(() => window.localStorage.clear());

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

  it("uses the same box for a 1–10 pain log while sending remains unavailable", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    await click("Pain");
    fireEvent.change(screen.getByRole("combobox", { name: "Intensity" }), { target: { value: "9" } });
    fireEvent.change(screen.getByRole("textbox", { name: "What happened?" }), { target: { value: "I rushed a decision." } });
    await click("Log pain");
    expect(service.logPain).toHaveBeenCalledWith("I rushed a decision.", 9, expect.any(Number), expect.any(AbortSignal));
    expect(conversation.send).not.toHaveBeenCalled();
  });

  it("retries the exact submitted turn and renders its committed Coach reply and journal proposal", async () => {
    const { service, conversation } = serviceFixture();
    const proposal = { proposal_id: "proposal1", confirmation_digest: "a".repeat(64), record: {
      type: "principle" as const, title: "Test assumptions", status: "active", data: { then: "Ask for evidence" },
    } };
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    conversation.send.mockRejectedValueOnce(new Error("Transport interrupted")).mockImplementationOnce(async (turn) => {
      service.thread.mockResolvedValue({
        id: turn.thread_id, title: "Private Coach thread", revision: 1, about_record: null,
        created_at: 1700000000000, updated_at: 1700000000000, messages: JSON.stringify([
          { id: turn.message_id, role: "user", parts: [{ type: "text", text: turn.text }] },
          { id: `reply-${turn.message_id}`, role: "assistant", parts: [{ type: "text", text: "What evidence would change your mind?" }] },
        ]),
      });
      return { thread_id: turn.thread_id, message_id: turn.message_id, revision: 1, mode: "principle", reply: "What evidence would change your mind?", proposal };
    });
    conversation.confirm.mockResolvedValue(draft);
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    expect(screen.getByText("Your model server")).toBeVisible();
    const input = screen.getByRole("textbox", { name: "Message Coach" });
    fireEvent.change(input, { target: { value: "How do I test assumptions?" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(conversation.send).not.toHaveBeenCalled();
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    expect(screen.getByRole("alert")).toHaveTextContent("Retry sends the same turn.");
    await click("Retry message");
    expect(conversation.send.mock.calls[0][0]).toEqual(conversation.send.mock.calls[1][0]);
    expect(screen.getByText("What evidence would change your mind?")).toBeVisible();
    await click("Save to journal");
    expect(conversation.confirm).toHaveBeenCalledWith(proposal, expect.any(AbortSignal));
    await click("Keep");
    expect(service.keep).toHaveBeenCalledWith(draft, expect.any(AbortSignal));
  });
  it("explains a NEAR-only route refusal in plain language and sends nothing (#1474)", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    // The reason code is the one GET /api/coach/conversation/status returns for a NEAR-only text route.
    expect(await conversation.status.mock.results[0].value).toMatchObject({ available: false, reason: "coach_near_attestation_required" });
    expect(screen.getByText("The sealed model needs verification before Coach can send messages.")).toBeVisible();
    expect(screen.queryByText("Coach can’t send messages until a permitted model connection is ready.")).toBeNull();
    expect(screen.getByText("Sealed model verification unavailable")).toBeVisible();
    const input = screen.getByRole("textbox", { name: "Message Coach" });
    expect(input).toHaveAttribute("readonly");
    fireEvent.change(input, { target: { value: "Help me decide." } });
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    expect(conversation.send).not.toHaveBeenCalled();
  });

  it("names the NEAR verification when the route refuses a turn the status allowed (#1474)", async () => {
    const { service, conversation } = serviceFixture();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    conversation.send.mockRejectedValueOnce(new CoachRequestError(503, "coach_near_attestation_required"))
      .mockRejectedValueOnce(new CoachRequestError(503, "coach_turn_timed_out"));
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    const input = screen.getByRole("textbox", { name: "Message Coach" });
    fireEvent.change(input, { target: { value: "Help me decide." } });
    await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
    expect(screen.getByRole("alert")).toHaveTextContent("The sealed model needs verification before Coach can send messages.");
    await click("Retry message");
    expect(screen.getByRole("alert")).toHaveTextContent("The verified Coach connection is unavailable. Try again when it is ready.");
  });

  it("uses Esc to step back one level at a time: pain scale, dialog, record, search (#1475)", async () => {
    const { service, conversation, setTrash } = serviceFixture();
    setTrash(snapshot);
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    const pane = screen.getByRole("region", { name: "Coach" });

    await click("Pain");
    const painBox = screen.getByRole("textbox", { name: "What happened?" });
    fireEvent.keyDown(painBox, { key: "Escape" });
    expect(screen.getByRole("textbox", { name: "Message Coach" })).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Intensity" })).toBeNull();
    expect(screen.getByRole("button", { name: "Pain" })).toHaveAttribute("aria-pressed", "false");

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

  it("uses Esc to close an open conversation and keep the list (#1475)", async () => {
    const { service, conversation } = serviceFixture();
    service.threads.mockResolvedValue([{ id: "thread1", title: "Private Coach thread", about_record: null, mode: null, created_at: 1700000000000, updated_at: 1700000000000 }]);
    service.thread.mockResolvedValue({
      id: "thread1", title: "Private Coach thread", revision: 1, about_record: null,
      created_at: 1700000000000, updated_at: 1700000000000,
      messages: JSON.stringify([{ id: "m1", role: "user", parts: [{ type: "text", text: "A private question" }] }]),
    });
    await act(async () => { render(<CoachPane active ownerKey="private" service={service} conversation={conversation} />); });
    await click("Conversations");
    await click("Private Coach thread");
    expect(screen.getByText("A private question")).toBeVisible();
    await act(async () => { fireEvent.keyDown(screen.getByRole("region", { name: "Coach" }), { key: "Escape" }); });
    expect(screen.queryByText("A private question")).toBeNull();
    expect(screen.getByRole("button", { name: "Private Coach thread" })).toBeVisible();
  });

  it("binds a conversation about a record to its exact displayed revision", async () => {
    const { service, conversation } = serviceFixture();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    await act(async () => { render(<CoachPane active ownerKey="private" recordId={kept.record.id} service={service} conversation={conversation} />); });
    expect(screen.getByText("Your model server")).toBeVisible();
    await click("Start a conversation");
    expect(screen.getByRole("textbox", { name: "Message Coach" })).toHaveValue("Help me think through this journal entry.");
    await click("Send message");
    expect(conversation.send).toHaveBeenCalledWith(expect.objectContaining({
      expected_revision: 0, about_record_id: kept.record.id, about_record_revision: kept.revision,
    }), expect.any(AbortSignal));
  });

});
