import "@testing-library/jest-dom/vitest";

import { createRef } from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CoachRequestError, type CoachConversationService, type CoachJournalService } from "../../lib/coachClient";
import type { CoachRecordView, CoachTrashItem } from "../../lib/coachContracts";
import { useCoachDockStore } from "../../stores/coachDockStore";
import { COACH_STARTER_PROMPTS, CoachDockPanel } from "./CoachDockPanel";
import { CockpitConversationDock } from "./CockpitConversationDock";

const kept: CoachRecordView = {
  revision: 3,
  record: {
    id: "principle1",
    title: "Test assumptions",
    confirmed: 1,
    type: "principle",
    status: "active",
    data: '{"then":"Ask for evidence"}',
    thread_id: null,
    due_at: null,
    created_at: 1700000000000,
    updated_at: 1700000000000,
  },
};

const draft: CoachRecordView = {
  revision: 5,
  record: { ...kept.record, id: "draft1", title: "A private draft", confirmed: 0 },
};

const trashItem: CoachTrashItem = {
  collection: "records",
  document: draft.record,
  revision: 6,
  deleted_at: 1700001000000,
};

function serviceFixture() {
  const service = {
    logPain: vi.fn<CoachJournalService["logPain"]>(async () => kept),
    records: vi.fn<CoachJournalService["records"]>(async () => [kept]),
    search: vi.fn<CoachJournalService["search"]>(async () => [kept.record]),
    record: vi.fn<CoachJournalService["record"]>(async () => kept),
    save: vi.fn<CoachJournalService["save"]>(async () => kept),
    keep: vi.fn<CoachJournalService["keep"]>(async () => ({ ...draft.record, confirmed: 1 })),
    outcome: vi.fn<CoachJournalService["outcome"]>(async () => undefined),
    trash: vi.fn<CoachJournalService["trash"]>(async () => ({
      items: [],
      total: 0,
      confirmation_digest: "a".repeat(64),
    })),
    move: vi.fn<CoachJournalService["move"]>(async () => trashItem),
    restore: vi.fn<CoachJournalService["restore"]>(async () => draft.record),
    delete: vi.fn<CoachJournalService["delete"]>(async () => ({ deleted: true })),
    empty: vi.fn<CoachJournalService["empty"]>(async () => ({ deleted_count: 0 })),
    threads: vi.fn<CoachJournalService["threads"]>(async () => []),
    thread: vi.fn<CoachJournalService["thread"]>(),
    activity: vi.fn<CoachJournalService["activity"]>(async () => []),
    rhythm: vi.fn<CoachJournalService["rhythm"]>(async () => ({
      rules: {},
      started: null,
      since: {},
      rest_days: [],
    })),
    done: vi.fn<CoachJournalService["done"]>(),
  };
  const conversation = {
    status: vi.fn<CoachConversationService["status"]>(async () => ({
      available: false,
      reason: "coach_near_attestation_required",
      privacy: "unverified",
    })),
    send: vi.fn<CoachConversationService["send"]>(),
    confirm: vi.fn<CoachConversationService["confirm"]>(),
  };
  return { service, conversation };
}

async function click(name: string) {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
}

describe("CoachDockPanel", () => {
  beforeEach(() => {
    window.localStorage.clear();
    useCoachDockStore.getState().reset();
  });

  it("never fetches Coach endpoints while inactive", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => {
      render(<CoachDockPanel active={false} service={service} conversation={conversation} />);
    });
    expect(conversation.status).not.toHaveBeenCalled();
    expect(service.threads).not.toHaveBeenCalled();
    expect(service.thread).not.toHaveBeenCalled();
  });

  it("supports offline 1–10 pain logging and Esc exit while sending is unavailable", async () => {
    const { service, conversation } = serviceFixture();
    await act(async () => {
      render(<CoachDockPanel active service={service} conversation={conversation} />);
    });

    expect(screen.getByText("Sealed model verification unavailable")).toBeVisible();
    expect(screen.getByText("The sealed model needs verification before Coach can send messages.")).toBeVisible();
    const input = screen.getByRole("textbox", { name: "Message Coach" });
    expect(input).toHaveAttribute("readonly");
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();

    await click("Pain");
    const painBox = screen.getByRole("textbox", { name: "What happened?" });
    fireEvent.keyDown(painBox, { key: "Escape" });
    expect(screen.getByRole("textbox", { name: "Message Coach" })).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Intensity" })).toBeNull();

    await click("Pain");
    fireEvent.change(screen.getByRole("combobox", { name: "Intensity" }), { target: { value: "8" } });
    fireEvent.change(screen.getByRole("textbox", { name: "What happened?" }), {
      target: { value: "Rushed a choice." },
    });
    await click("Log pain");

    expect(service.logPain).toHaveBeenCalledWith("Rushed a choice.", 8, expect.any(Number), expect.any(AbortSignal));
    expect(conversation.send).not.toHaveBeenCalled();
    expect(useCoachDockStore.getState().journalVersion).toBe(1);
  });

  it("fills starter prompts, retries exact turn idempotently, and confirms/keeps/discards proposals", async () => {
    const { service, conversation } = serviceFixture();
    const onOpenCoachRecord = vi.fn();
    const proposal = {
      proposal_id: "proposal1",
      confirmation_digest: "a".repeat(64),
      record: {
        type: "principle" as const,
        title: "Test assumptions",
        status: "active",
        data: { then: "Ask for evidence" },
      },
    };
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    conversation.send
      .mockRejectedValueOnce(new CoachRequestError(503, "coach_turn_timed_out"))
      .mockImplementationOnce(async (turn) => {
        service.threads.mockResolvedValue([
          {
            id: turn.thread_id,
            title: "Private Coach thread",
            about_record: null,
            mode: null,
            created_at: 1700000000000,
            updated_at: 1700000000000,
          },
        ]);
        service.thread.mockResolvedValue({
          id: turn.thread_id,
          title: "Private Coach thread",
          revision: 1,
          about_record: null,
          created_at: 1700000000000,
          updated_at: 1700000000000,
          messages: JSON.stringify([
            { id: turn.message_id, role: "user", parts: [{ type: "text", text: turn.text }] },
            {
              id: `reply-${turn.message_id}`,
              role: "assistant",
              parts: [
                { type: "text", text: "What evidence would change your mind?" },
                { type: "coach-record", record_id: "rec-ref-1" },
              ],
            },
          ]),
        });
        return {
          thread_id: turn.thread_id,
          message_id: turn.message_id,
          revision: 1,
          mode: "principle",
          reply: "What evidence would change your mind?",
          proposal,
        };
      });
    conversation.confirm.mockResolvedValue(draft);

    await act(async () => {
      render(
        <CoachDockPanel
          active
          service={service}
          conversation={conversation}
          onOpenCoachRecord={onOpenCoachRecord}
        />,
      );
    });

    expect(screen.getByText("Your model server")).toBeVisible();
    const starters = screen.getByRole("group", { name: "Suggested Coach prompts" });
    expect(within(starters).getAllByRole("button")).toHaveLength(COACH_STARTER_PROMPTS.length);
    await act(async () => {
      fireEvent.click(within(starters).getByRole("button", { name: COACH_STARTER_PROMPTS[0] }));
    });
    const input = screen.getByRole("textbox", { name: "Message Coach" });
    expect(input).toHaveValue(COACH_STARTER_PROMPTS[0]);
    expect(conversation.send).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(conversation.send).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.keyDown(input, { key: "Enter" });
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The verified Coach connection is unavailable. Try again when it is ready.",
    );

    await click("Retry message");
    expect(conversation.send.mock.calls[0][0]).toEqual(conversation.send.mock.calls[1][0]);
    expect(screen.getByText("What evidence would change your mind?")).toBeVisible();

    await click("Open record");
    expect(onOpenCoachRecord).toHaveBeenCalledWith("rec-ref-1");

    expect(screen.getByText("Save or dismiss the suggested entry before continuing.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();

    await click("Save to journal");
    expect(conversation.confirm).toHaveBeenCalledWith(proposal, expect.any(AbortSignal));

    await click("Keep");
    expect(service.keep).toHaveBeenCalledWith(draft, expect.any(AbortSignal));
    expect(useCoachDockStore.getState().journalVersion).toBeGreaterThanOrEqual(3);
  });

  it("renders removable About chip from cue and binds about_record_id unless dismissed", async () => {
    const { service, conversation } = serviceFixture();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    conversation.send.mockImplementation(async (turn) => {
      service.thread.mockResolvedValue({
        id: turn.thread_id,
        title: "About thread",
        revision: 1,
        about_record: turn.about_record_id ?? null,
        created_at: 1700000000000,
        updated_at: 1700000000000,
        messages: JSON.stringify([{ id: turn.message_id, role: "user", parts: [{ type: "text", text: turn.text }] }]),
      });
      return {
        thread_id: turn.thread_id,
        message_id: turn.message_id,
        revision: 1,
        mode: "guide" as const,
        reply: "Let us examine it.",
        proposal: null,
      };
    });

    useCoachDockStore.getState().startCoachCue("Help me think through this journal entry.", {
      id: kept.record.id,
      revision: kept.revision,
      title: kept.record.title,
    });

    await act(async () => {
      render(<CoachDockPanel active service={service} conversation={conversation} />);
    });

    expect(screen.getByTestId("coach-about-chip")).toHaveTextContent(`About: ${kept.record.title}`);
    await click("Remove attached record");
    expect(screen.queryByTestId("coach-about-chip")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Message Coach" })).toHaveValue(
      "Help me think through this journal entry.",
    );

    await click("Send message");
    expect(conversation.send.mock.calls[0][0]).not.toHaveProperty("about_record_id");
  });

  it("integrates Assistant/Coach mode switch and section context pill inside CockpitConversationDock", async () => {
    const { service, conversation } = serviceFixture();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    const onChatModeChange = vi.fn((mode: "assistant" | "coach") => useCoachDockStore.getState().setChatMode(mode));

    const { rerender } = render(
      <CockpitConversationDock
        open
        onToggle={() => {}}
        coachAvailable
        chatMode="assistant"
        onChatModeChange={onChatModeChange}
        activeSection="reports"
        coachService={service}
        coachConversation={conversation}
        sessionTitle="New chat"
        sessions={[]}
        currentSessionId={null}
        onSwitchSession={() => {}}
        onNewSession={() => {}}
        messages={[]}
        isAgentBusy={false}
        activity={{ label: "Idle", detail: "Ready.", tone: "neutral" }}
        roleLabel={(entry) => entry.role}
        ageLabel={() => "now"}
        composerValue=""
        onComposerChange={() => {}}
        onSubmit={(event) => event.preventDefault()}
        inputRef={createRef<HTMLTextAreaElement>()}
        placeholder="Message Seraph…"
        submitDisabled
      />,
    );

    expect(screen.getByTestId("chat-mode-switch")).toBeInTheDocument();
    expect(screen.getByTestId("chat-mode-assistant")).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("chat-mode-coach")).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByTestId("cockpit-dock-context-pill")).toHaveTextContent("Viewing: Reports");
    expect(screen.queryByTestId("coach-dock-panel")).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByTestId("chat-mode-coach"));
    });
    expect(onChatModeChange).toHaveBeenCalledWith("coach");

    await act(async () => {
      rerender(
        <CockpitConversationDock
          open
          onToggle={() => {}}
          coachAvailable
          chatMode="coach"
          onChatModeChange={onChatModeChange}
          activeSection="reports"
          coachService={service}
          coachConversation={conversation}
          sessionTitle="New chat"
          sessions={[]}
          currentSessionId={null}
          onSwitchSession={() => {}}
          onNewSession={() => {}}
          messages={[]}
          isAgentBusy={false}
          activity={{ label: "Idle", detail: "Ready.", tone: "neutral" }}
          roleLabel={(entry) => entry.role}
          ageLabel={() => "now"}
          composerValue=""
          onComposerChange={() => {}}
          onSubmit={(event) => event.preventDefault()}
          inputRef={createRef<HTMLTextAreaElement>()}
          placeholder="Message Seraph…"
          submitDisabled
        />,
      );
    });

    expect(screen.getByTestId("coach-dock-panel")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse conversation" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Message Seraph")).toBeNull();
    expect(screen.queryByTestId("cockpit-dock-context-pill")).toBeNull();
  });

  it("clears stale error/pending state and aborts in-flight requests when activeThreadId changes externally", async () => {
    const { service, conversation } = serviceFixture();
    conversation.status.mockResolvedValue({ available: true, reason: null, privacy: "own_server" });
    service.threads.mockResolvedValue([
      {
        id: "t-other",
        title: "Other thread",
        about_record: null,
        mode: null,
        created_at: 1700000000000,
        updated_at: 1700000000000,
      },
    ]);
    service.thread.mockResolvedValue({
      id: "t-other",
      title: "Other thread",
      revision: 1,
      about_record: null,
      created_at: 1700000000000,
      updated_at: 1700000000000,
      messages: "[]",
    });
    conversation.send.mockRejectedValueOnce(new CoachRequestError(503, "coach_turn_timed_out"));

    await act(async () => {
      render(<CoachDockPanel active service={service} conversation={conversation} />);
    });

    const input = screen.getByRole("textbox", { name: "Message Coach" });
    fireEvent.change(input, { target: { value: "First thread thought" } });
    await act(async () => {
      fireEvent.keyDown(input, { key: "Enter" });
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The verified Coach connection is unavailable. Try again when it is ready.",
    );
    expect(screen.getByRole("button", { name: "Retry message" })).toBeInTheDocument();

    await act(async () => {
      useCoachDockStore.getState().openCoachThread("t-other");
    });

    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry message" })).toBeNull();
  });

  it("resets in-memory Coach dock state across owner changes and null logout bindings", () => {
    const store = useCoachDockStore.getState();
    store.bindOwner("operator:a");
    store.startCoachCue("Private cue", { id: "rec-a", revision: 1, title: "Private title" });
    store.openCoachThread("thread-a");

    expect(useCoachDockStore.getState().ownerKey).toBe("operator:a");
    expect(useCoachDockStore.getState().activeThreadId).toBe("thread-a");

    useCoachDockStore.getState().bindOwner("operator:b");
    expect(useCoachDockStore.getState().ownerKey).toBe("operator:b");
    expect(useCoachDockStore.getState().chatMode).toBe("assistant");
    expect(useCoachDockStore.getState().activeThreadId).toBeNull();
    expect(useCoachDockStore.getState().cue).toBeNull();

    useCoachDockStore.getState().openCoachThread("thread-b");
    useCoachDockStore.getState().bindOwner(null);
    expect(useCoachDockStore.getState().ownerKey).toBeNull();
    expect(useCoachDockStore.getState().activeThreadId).toBeNull();
    expect(useCoachDockStore.getState().chatMode).toBe("assistant");
  });
});
