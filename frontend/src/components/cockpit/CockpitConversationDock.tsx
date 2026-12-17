import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode, type RefObject } from "react";

import type { CoachConversationService, CoachJournalService } from "../../lib/coachClient";
import type { ChatDockMode } from "../../stores/coachDockStore";
import type { CockpitSection } from "../../stores/cockpitLayoutStore";
import { Markdown } from "../chat/Markdown";
import { OpenSettingsButton } from "../chat/OpenSettingsButton";
import { Button, buttonClassName, Field, Pill, Select, Textarea, ToneDot } from "../ui";
import type { ChatMessage } from "../../types";
import { CoachDockPanel } from "./CoachDockPanel";
import { COCKPIT_SECTION_LABELS } from "./cockpitConstants";

export interface ConversationActivity {
  label: string;
  detail: string;
  tone: "neutral" | "active" | "warning" | "error" | "success" | "muted";
}

export interface CockpitConversationDockProps {
  open: boolean;
  onToggle: () => void;
  sessionTitle: string;
  sessions: Array<{ id: string; title: string; updated_at?: string | null; last_message?: string | null }>;
  currentSessionId: string | null;
  onSwitchSession: (sessionId: string) => void;
  onNewSession: () => void;
  messages: ChatMessage[];
  isAgentBusy: boolean;
  activity: ConversationActivity;
  roleLabel: (message: ChatMessage) => string;
  ageLabel: (timestamp: number) => string;
  /** Opens the approvals surface for an approval request in the thread. */
  onOpenApprovals?: (approvalId?: string) => void;
  /** Onboarding prompt/skip controls while onboarding is active. */
  onboarding?: ReactNode;
  composerValue: string;
  onComposerChange: (value: string) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  placeholder: string;
  submitDisabled: boolean;
  coachAvailable?: boolean;
  chatMode?: ChatDockMode;
  onChatModeChange?: (mode: ChatDockMode) => void;
  activeSection?: string;
  onOpenCoachRecord?: (recordId: string) => void;
  coachService?: CoachJournalService;
  coachConversation?: CoachConversationService;
}

/** Starters for an empty thread. Choosing one fills the composer; nothing is sent until the operator sends it. */
export const STARTER_PROMPTS = [
  "What can you help me with?",
  "Help me set my first goal.",
  "Plan my day with me.",
] as const;

const UNTITLED = "New Conversation";
const COMPOSER_MAX_HEIGHT = 200;

/** A thread name the operator can recognise: its title, or when it has none, its date and last line. */
export function threadLabel(session: { title: string; updated_at?: string | null; last_message?: string | null }): string {
  const title = session.title?.trim();
  if (title && title !== UNTITLED) return title;
  const at = session.updated_at ? new Date(session.updated_at.includes("T") ? session.updated_at : session.updated_at.replace(" ", "T")) : null;
  const day = at && Number.isFinite(at.getTime()) ? at.toLocaleDateString(undefined, { month: "short", day: "numeric" }) : null;
  const line = session.last_message?.replace(/\s+/g, " ").trim();
  const snippet = line ? (line.length > 44 ? `${line.slice(0, 43).trimEnd()}…` : line) : "Untitled chat";
  return day ? `${day} · ${snippet}` : snippet;
}

/** The Conversation window's subtitle: the thread's recognisable name, or a new thread. */
export function conversationWindowMeta(session: { title: string; updated_at?: string | null; last_message?: string | null } | null | undefined): string {
  return session ? threadLabel(session) : "New thread · saved after the first reply";
}

/** Who a message is from, in plain words. Seraph's unprompted messages are still Seraph's. */
function speaker(message: ChatMessage, roleLabel: (message: ChatMessage) => string): string {
  switch (message.role) {
    case "agent":
    case "proactive":
      return "Seraph";
    case "user":
      return "You";
    case "approval":
      return "Needs your approval";
    case "clarification":
      return "Seraph asks";
    case "error":
      return "Problem";
    case "step":
      return message.toolUsed ? `Step · ${message.toolUsed}` : "Step";
    default:
      return roleLabel(message);
  }
}

/**
 * Conversation with Seraph as a first-class, always-findable surface (#1172).
 * It replaces the thin bottom composer plus the hidden "Conversation" window:
 * the thread, what Seraph is doing now and the composer live together
 * in a dock that every section keeps visible.
 */
export function CockpitConversationDock(props: CockpitConversationDockProps) {
  const {
    open, onToggle, sessionTitle, sessions, currentSessionId, onSwitchSession, onNewSession,
    messages, isAgentBusy, activity, roleLabel, ageLabel, onOpenApprovals, onboarding,
    composerValue, onComposerChange, onSubmit, inputRef, placeholder, submitDisabled,
    coachAvailable = false, chatMode: chatModeProp, onChatModeChange, activeSection,
    onOpenCoachRecord, coachService, coachConversation,
  } = props;
  const [uncontrolledMode, setUncontrolledMode] = useState<ChatDockMode>("assistant");
  const effectiveMode = chatModeProp ?? uncontrolledMode;
  const isCoachMode = effectiveMode === "coach" && coachAvailable;
  const handleModeChange = (next: ChatDockMode) => {
    if (chatModeProp === undefined) setUncontrolledMode(next);
    onChatModeChange?.(next);
  };
  const contextLabel = activeSection && activeSection !== "home" && activeSection !== "today"
    ? COCKPIT_SECTION_LABELS[activeSection as CockpitSection]
      ?? `${activeSection.charAt(0).toUpperCase()}${activeSection.slice(1)}`
    : null;
  const feedRef = useRef<HTMLDivElement | null>(null);
  const lastMessageId = messages[messages.length - 1]?.id;

  useEffect(() => {
    const feed = feedRef.current;
    if (!feed || !open || isCoachMode) return;
    feed.scrollTop = feed.scrollHeight;
  }, [lastMessageId, isAgentBusy, open, isCoachMode]);

  // The composer grows with what is typed, up to a limit, then scrolls.
  useLayoutEffect(() => {
    const field = inputRef.current;
    if (!field || !open || isCoachMode) return;
    field.style.height = "";
    if (!composerValue) return; // Empty: the stylesheet's one-line height applies.
    field.style.height = "auto";
    if (field.scrollHeight > 0) field.style.height = `${Math.min(field.scrollHeight, COMPOSER_MAX_HEIGHT)}px`;
  }, [composerValue, open, isCoachMode, inputRef]);

  // Enter sends; Shift+Enter (or Enter while an input method is composing) adds a line.
  // Safari reports the Enter that confirms a composition with isComposing
  // false but keyCode 229, and may fire it after compositionend (#1368).
  const composing = useRef(false);
  const handleComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== "Enter" || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.nativeEvent.isComposing || event.keyCode === 229 || event.nativeEvent.keyCode === 229 || composing.current) return;
    event.preventDefault();
    if (submitDisabled) return;
    event.currentTarget.form?.requestSubmit();
  };

  const fillComposer = (prompt: string) => {
    onComposerChange(prompt);
    inputRef.current?.focus();
  };

  // Idle is not news: one quiet line. Working, waiting, offline and faults keep their explanation.
  const quietActivity = activity.tone === "neutral";

  if (!open) {
    return (
      <aside className="cockpit-dock cockpit-dock--collapsed" aria-label="Conversation">
        <Button
          className="cockpit-dock-reopen"
          onClick={onToggle}
          aria-label={activity.tone === "error" || activity.tone === "warning" ? `Open conversation. Seraph · ${activity.label}: ${activity.detail}` : "Open conversation"}
          title="Open conversation (Shift+C)"
        >
          <ToneDot tone={activity.tone === "error" ? "bad" : activity.tone === "warning" ? "warn" : "good"} />
          <span className="cockpit-dock-reopen-label">Chat</span>
        </Button>
      </aside>
    );
  }

  return (
    <aside className="cockpit-dock" aria-label="Conversation" data-testid="cockpit-conversation-dock">
      <header className="cockpit-dock-header">
        <div className="cockpit-dock-title-row">
          <h2 className="cockpit-dock-title">Conversation</h2>
          <div className="cockpit-dock-actions">
            {!isCoachMode ? (
              <Button size="compact" onClick={onNewSession} title="Start a blank thread. Earlier threads stay in the list.">
                New thread
              </Button>
            ) : null}
            <Button
              variant="quiet"
              size="compact"
              iconOnly
              onClick={onToggle}
              aria-label="Collapse conversation"
              title="Collapse conversation"
            >
              <span aria-hidden="true">→</span>
            </Button>
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="inline-flex items-center gap-1" role="group" aria-label="Chat mode" data-testid="chat-mode-switch">
            <Button
              size="compact"
              variant={!isCoachMode ? "primary" : "quiet"}
              aria-pressed={!isCoachMode}
              data-testid="chat-mode-assistant"
              onClick={() => handleModeChange("assistant")}
            >
              Assistant
            </Button>
            {coachAvailable ? (
              <Button
                size="compact"
                variant={isCoachMode ? "primary" : "quiet"}
                aria-pressed={isCoachMode}
                data-testid="chat-mode-coach"
                onClick={() => handleModeChange("coach")}
              >
                Coach
              </Button>
            ) : null}
          </div>
          {!isCoachMode && contextLabel ? (
            <Pill tone="info" data-testid="cockpit-dock-context-pill">
              Viewing: {contextLabel}
            </Pill>
          ) : null}
        </div>
        {!isCoachMode ? (
          <>
            <Field label="Thread" hideLabel className="cockpit-dock-thread">
              <Select
                value={currentSessionId ?? ""}
                onChange={(event) => {
                  if (event.target.value) onSwitchSession(event.target.value);
                }}
              >
                {currentSessionId === null || !sessions.some((session) => session.id === currentSessionId) ? (
                  <option value="">{sessionTitle}</option>
                ) : null}
                {sessions.slice(0, 20).map((session) => (
                  <option key={session.id} value={session.id}>{threadLabel(session)}</option>
                ))}
              </Select>
            </Field>
            {quietActivity ? (
              <div className="cockpit-dock-activity cockpit-dock-activity--quiet" role="status" aria-live="polite" data-testid="cockpit-seraph-activity" title={`${activity.label}: ${activity.detail}`}>
                <ToneDot tone="good" />
                <span className="cockpit-dock-activity-label">Seraph is ready</span>
                <span className="sr-only">{`${activity.label}: ${activity.detail}`}</span>
              </div>
            ) : (
              <div className={`cockpit-dock-activity cockpit-dock-activity--${activity.tone}`} role="status" aria-live="polite" data-testid="cockpit-seraph-activity">
                <span className="cockpit-dock-activity-label">Seraph · {activity.label}</span>
                <span className="cockpit-dock-activity-detail">{activity.detail}</span>
              </div>
            )}
          </>
        ) : null}
      </header>

      {isCoachMode ? (
        <CoachDockPanel
          active={open && coachAvailable}
          service={coachService}
          conversation={coachConversation}
          onOpenCoachRecord={onOpenCoachRecord}
        />
      ) : (
        <>
          {onboarding}

          <div className="cockpit-dock-feed retro-scrollbar" ref={feedRef} role="log" aria-label="Messages" tabIndex={0}>
            {messages.map((message) => (
              <article key={message.id} className={`cockpit-dock-message cockpit-dock-message--${message.role}`}>
                <div className="cockpit-dock-message-meta">
                  <span className="cockpit-dock-message-role">{speaker(message, roleLabel)}</span>
                  <span className="cockpit-dock-message-age">{ageLabel(message.timestamp)}</span>
                </div>
                {message.role === "agent" || message.role === "proactive" ? (
                  <Markdown className="cockpit-dock-message-body">{message.content}</Markdown>
                ) : (
                  <div className="cockpit-dock-message-body">{message.content}</div>
                )}
                <OpenSettingsButton message={message} className={buttonClassName({ size: "compact", className: "cockpit-dock-message-action" })} />
                {message.role === "approval" && onOpenApprovals ? (
                  <Button
                    size="compact"
                    className="cockpit-dock-message-action"
                    onClick={() => onOpenApprovals(message.approvalId)}
                  >
                    Review approval
                  </Button>
                ) : null}
              </article>
            ))}
            {isAgentBusy ? (
              <div className="cockpit-dock-message cockpit-dock-message--pending" aria-live="polite">
                <div className="cockpit-dock-message-body">
                  Seraph is responding
                  <span className="cockpit-thinking-inline" aria-hidden="true">
                    <span className="thinking-dot">.</span>
                    <span className="thinking-dot">.</span>
                    <span className="thinking-dot">.</span>
                  </span>
                </div>
              </div>
            ) : null}
            {messages.length === 0 && !isAgentBusy ? (
              <div className="cockpit-dock-empty">
                <p className="cockpit-dock-empty-title">What would you like to do?</p>
                <p>Ask in your own words, or start with one of these.</p>
                <div className="cockpit-dock-starters" role="group" aria-label="Suggested first messages">
                  {STARTER_PROMPTS.map((prompt) => (
                    <Button key={prompt} className="cockpit-dock-starter" onClick={() => fillComposer(prompt)}>
                      {prompt}
                    </Button>
                  ))}
                </div>
              </div>
            ) : null}
          </div>

          <form className="cockpit-composer" onSubmit={onSubmit}>
            <Field id="cockpit-composer-input" label="Message Seraph" hideLabel help="Enter to send · Shift+Enter for a new line">
              <div className="cockpit-composer-row">
                <Textarea
                  ref={inputRef}
                  rows={1}
                  value={composerValue}
                  onChange={(event) => onComposerChange(event.target.value)}
                  onKeyDown={handleComposerKeyDown}
                  onCompositionStart={() => { composing.current = true; }}
                  onCompositionEnd={() => { composing.current = false; }}
                  onBlur={() => { composing.current = false; }}
                  placeholder={placeholder}
                  className="cockpit-composer-field"
                  disabled={isAgentBusy}
                  autoComplete="off"
                />
                <Button type="submit" variant="primary" className="cockpit-dock-send" disabled={submitDisabled}>
                  {isAgentBusy ? (
                    <>
                      <span className="cockpit-send-spinner" aria-hidden="true">
                        <span className="thinking-dot">.</span>
                        <span className="thinking-dot">.</span>
                        <span className="thinking-dot">.</span>
                      </span>
                      <span>Working</span>
                    </>
                  ) : (
                    "Send"
                  )}
                </Button>
              </div>
            </Field>
          </form>
        </>
      )}
    </aside>
  );
}
