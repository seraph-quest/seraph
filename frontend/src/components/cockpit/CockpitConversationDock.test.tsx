import { createRef, useState, type FormEvent } from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { CockpitConversationDock, STARTER_PROMPTS, conversationWindowMeta, threadLabel, type CockpitConversationDockProps } from "./CockpitConversationDock";
import type { ChatMessage } from "../../types";

const message = (overrides: Partial<ChatMessage>): ChatMessage => ({
  id: "m1", role: "agent", content: "", timestamp: 1, sessionId: "s", ...overrides,
});

function Harness({ onSend, ...overrides }: Partial<CockpitConversationDockProps> & { onSend?: (text: string) => void }) {
  const [value, setValue] = useState(overrides.composerValue ?? "");
  const inputRef = overrides.inputRef ?? createRef<HTMLTextAreaElement>();
  return (
    <CockpitConversationDock
      open
      onToggle={() => {}}
      sessionTitle="New chat"
      sessions={[]}
      currentSessionId={null}
      onSwitchSession={() => {}}
      onNewSession={() => {}}
      messages={[]}
      isAgentBusy={false}
      activity={{ label: "Idle", detail: "Linked and ready for a new directive.", tone: "neutral" }}
      roleLabel={(entry) => entry.role}
      ageLabel={() => "now"}
      placeholder="Message Seraph…"
      submitDisabled={!value.trim()}
      {...overrides}
      inputRef={inputRef}
      composerValue={value}
      onComposerChange={setValue}
      onSubmit={(event: FormEvent<HTMLFormElement>) => { event.preventDefault(); onSend?.(value); }}
    />
  );
}

describe("CockpitConversationDock composer", () => {
  it("renders only one unified composer with no mode switch or Coach dock", () => {
    render(<Harness />);
    expect(screen.queryByTestId("chat-mode-switch")).not.toBeInTheDocument();
    expect(screen.queryByTestId("chat-mode-coach")).not.toBeInTheDocument();
    expect(screen.queryByTestId("coach-dock-panel")).not.toBeInTheDocument();
    expect(screen.getAllByRole("textbox")).toHaveLength(1);
  });

  it("is a multi-line field: Enter sends, Shift+Enter does not", () => {
    const onSend = vi.fn();
    render(<Harness onSend={onSend} />);
    const field = screen.getByLabelText("Message Seraph");
    expect(field.tagName).toBe("TEXTAREA");
    fireEvent.change(field, { target: { value: "first line\nsecond line" } });
    expect(field).toHaveValue("first line\nsecond line");
    fireEvent.keyDown(field, { key: "Enter", shiftKey: true });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.keyDown(field, { key: "Enter" });
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend).toHaveBeenCalledWith("first line\nsecond line");
    expect(screen.getByText("Enter to send · Shift+Enter for a new line")).toBeInTheDocument();
  });

  it("does not send on Enter while an input method is composing, or when there is nothing to send", () => {
    const onSend = vi.fn();
    render(<Harness onSend={onSend} />);
    const field = screen.getByLabelText("Message Seraph");
    fireEvent.keyDown(field, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: "こんにちは" } });
    fireEvent.keyDown(field, { key: "Enter", isComposing: true });
    expect(onSend).not.toHaveBeenCalled();
  });

  it("does not send on Safari's composition Enter (keyCode 229), or between compositionstart and compositionend", () => {
    const onSend = vi.fn();
    render(<Harness onSend={onSend} />);
    const field = screen.getByLabelText("Message Seraph");
    fireEvent.change(field, { target: { value: "にほんご" } });
    fireEvent.keyDown(field, { key: "Enter", keyCode: 229 });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.compositionStart(field);
    fireEvent.keyDown(field, { key: "Enter", keyCode: 13 });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.compositionEnd(field);
    fireEvent.keyDown(field, { key: "Enter", keyCode: 13 });
    expect(onSend).toHaveBeenCalledTimes(1);
  });

  it("does not stay stuck in composition when the field loses focus without compositionend", () => {
    const onSend = vi.fn();
    render(<Harness onSend={onSend} />);
    const field = screen.getByLabelText("Message Seraph");
    fireEvent.change(field, { target: { value: "hello" } });
    fireEvent.compositionStart(field);
    fireEvent.blur(field);           // some input methods never send compositionend
    fireEvent.focus(field);
    fireEvent.keyDown(field, { key: "Enter", keyCode: 13 });
    expect(onSend).toHaveBeenCalledTimes(1);
  });
});

describe("CockpitConversationDock messages", () => {
  it("renders Seraph's replies as Markdown and the operator's text as typed", () => {
    render(<Harness messages={[
      message({ id: "u", role: "user", content: "use **stars** literally" }),
      message({ id: "a", role: "agent", content: "Do **this**:\n\n- one\n- two" }),
    ]} />);
    const feed = screen.getByRole("log", { name: "Messages" });
    expect(within(feed).getByText("use **stars** literally")).toBeInTheDocument();
    expect(feed.querySelector("strong")).toHaveTextContent("this");
    expect(feed.querySelectorAll("li")).toHaveLength(2);
  });

  it("names Seraph as the speaker of its unprompted messages", () => {
    render(<Harness
      roleLabel={(entry) => entry.interventionType ?? entry.role}
      messages={[
        message({ id: "p", role: "proactive", interventionType: "advisory", content: "A suggestion." }),
        message({ id: "e", role: "error", content: "Chat is paused." }),
        message({ id: "s", role: "step", toolUsed: "web_search", content: "Searching" }),
      ]}
    />);
    const feed = screen.getByRole("log", { name: "Messages" });
    expect(within(feed).queryByText("advisory")).not.toBeInTheDocument();
    expect(within(feed).getByText("Seraph")).toBeInTheDocument();
    expect(within(feed).getByText("Problem")).toBeInTheDocument();
    expect(within(feed).getByText("Step · web_search")).toBeInTheDocument();
  });
});

describe("CockpitConversationDock empty thread", () => {
  it("offers starters that fill the composer without sending", () => {
    const onSend = vi.fn();
    const inputRef = createRef<HTMLTextAreaElement>();
    render(<Harness onSend={onSend} inputRef={inputRef} />);
    const starters = screen.getByRole("group", { name: "Suggested first messages" });
    expect(within(starters).getAllByRole("button")).toHaveLength(STARTER_PROMPTS.length);
    fireEvent.click(within(starters).getByRole("button", { name: STARTER_PROMPTS[1] }));
    expect(screen.getByLabelText("Message Seraph")).toHaveValue(STARTER_PROMPTS[1]);
    expect(inputRef.current).toHaveFocus();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("hides the starters once the thread has a message", () => {
    render(<Harness messages={[message({ content: "Hello" })]} />);
    expect(screen.queryByRole("group", { name: "Suggested first messages" })).not.toBeInTheDocument();
  });
});

describe("CockpitConversationDock activity", () => {
  it("shows one quiet line when idle and keeps the explanation on hover", () => {
    render(<Harness activity={{ label: "Partial context", detail: "The observer has not refreshed its sources for this session yet.", tone: "neutral" }} />);
    const activity = screen.getByTestId("cockpit-seraph-activity");
    expect(activity).toHaveTextContent("Seraph is ready");
    // Visibly one quiet line: no detail line is drawn.
    expect(activity.querySelector(".cockpit-dock-activity-detail")).toBeNull();
    expect(activity).toHaveAttribute("title", expect.stringContaining("Partial context"));
    // The explanation is still in the live region for screen readers, not only in the tooltip.
    expect(activity.querySelector(".sr-only")).toHaveTextContent("Partial context: The observer has not refreshed its sources for this session yet.");
  });

  it("names a degraded status on the collapsed Chat tab for screen readers", () => {
    const { rerender } = render(<Harness open={false} activity={{ label: "Context degraded", detail: "A source failed: git.", tone: "warning" }} />);
    expect(screen.getByRole("button", { name: "Open conversation. Seraph · Context degraded: A source failed: git." })).toBeInTheDocument();
    rerender(<Harness open={false} activity={{ label: "Idle", detail: "Ready.", tone: "neutral" }} />);
    expect(screen.getByRole("button", { name: "Open conversation" })).toBeInTheDocument();
  });

  it.each(["active", "warning", "error", "muted", "success"] as const)("keeps the label and detail for the %s tone", (tone) => {
    render(<Harness activity={{ label: "Context degraded", detail: "A source failed: git.", tone }} />);
    const activity = screen.getByTestId("cockpit-seraph-activity");
    expect(activity).toHaveTextContent("Seraph · Context degraded");
    expect(activity).toHaveTextContent("A source failed: git.");
  });
});

describe("conversationWindowMeta", () => {
  it("names the Conversation window's thread the way the dock does, or says it is new", () => {
    expect(conversationWindowMeta(null)).toBe("New thread · saved after the first reply");
    expect(conversationWindowMeta({ title: "New Conversation", updated_at: null, last_message: "Plan the week" })).toBe("Plan the week");
    expect(conversationWindowMeta({ title: "Quarterly plan" })).toBe("Quarterly plan");
  });
});

describe("threadLabel", () => {
  it("uses the thread's own title when it has one", () => {
    expect(threadLabel({ title: "Quarterly plan", updated_at: "2026-11-25 12:08:05.669375", last_message: "x" })).toBe("Quarterly plan");
  });

  it("names an untitled thread by its date and last line", () => {
    const label = threadLabel({ title: "New Conversation", updated_at: "2026-11-25 12:08:05.669375", last_message: "Why  have you\nnot responded to my earlier question about the plan?" });
    const day = new Date("2026-11-25T12:08:05.669375").toLocaleDateString(undefined, { month: "short", day: "numeric" });
    expect(label).toBe(`${day} · Why have you not responded to my earlier qu…`);
    expect(label.length).toBeLessThanOrEqual(`${day} · `.length + 44);
  });

  it("falls back to a plain name when nothing is known", () => {
    expect(threadLabel({ title: "New Conversation" })).toBe("Untitled chat");
    expect(threadLabel({ title: "", updated_at: "not a date", last_message: null })).toBe("Untitled chat");
  });
});
