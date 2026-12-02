import { useEffect, useLayoutEffect, useRef, type FormEvent, type KeyboardEvent, type ReactNode, type RefObject } from "react";

import { Markdown } from "../chat/Markdown";
import { OpenSettingsButton } from "../chat/OpenSettingsButton";
import type { ChatMessage } from "../../types";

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
  } = props;
  const feedRef = useRef<HTMLDivElement | null>(null);
  const lastMessageId = messages[messages.length - 1]?.id;

  useEffect(() => {
    const feed = feedRef.current;
    if (!feed || !open) return;
    feed.scrollTop = feed.scrollHeight;
  }, [lastMessageId, isAgentBusy, open]);

  // The composer grows with what is typed, up to a limit, then scrolls.
  useLayoutEffect(() => {
    const field = inputRef.current;
    if (!field || !open) return;
    field.style.height = "";
    if (!composerValue) return; // Empty: the stylesheet's one-line height applies.
    field.style.height = "auto";
    if (field.scrollHeight > 0) field.style.height = `${Math.min(field.scrollHeight, COMPOSER_MAX_HEIGHT)}px`;
  }, [composerValue, open, inputRef]);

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
        <button
          type="button"
          className="cockpit-dock-reopen"
          onClick={onToggle}
          aria-label={activity.tone === "error" || activity.tone === "warning" ? `Open conversation. Seraph · ${activity.label}: ${activity.detail}` : "Open conversation"}
          title="Open conversation (Shift+C)"
        >
          <span className={`cockpit-status-dot cockpit-status-dot--${activity.tone === "error" ? "error" : activity.tone === "warning" ? "warning" : "ok"}`} aria-hidden="true" />
          <span className="cockpit-dock-reopen-label">Chat</span>
        </button>
      </aside>
    );
  }

  return (
    <aside className="cockpit-dock" aria-label="Conversation" data-testid="cockpit-conversation-dock">
      <header className="cockpit-dock-header">
        <div className="cockpit-dock-title-row">
          <h2 className="cockpit-dock-title">Conversation</h2>
          <div className="cockpit-dock-actions">
            <button type="button" className="cockpit-shell-button cockpit-shell-button--compact" onClick={onNewSession} title="Start a blank thread. Earlier threads stay in the list.">
              New thread
            </button>
            <button
              type="button"
              className="cockpit-shell-button cockpit-shell-button--compact cockpit-shell-button--icon"
              onClick={onToggle}
              aria-label="Collapse conversation"
              title="Collapse conversation"
            >
              <span aria-hidden="true">→</span>
            </button>
          </div>
        </div>
        <label className="cockpit-dock-thread">
          <span className="cockpit-visually-hidden">Thread</span>
          <select
            value={currentSessionId ?? ""}
            onChange={(event) => {
              if (event.target.value) onSwitchSession(event.target.value);
            }}
            aria-label="Thread"
          >
            {currentSessionId === null || !sessions.some((session) => session.id === currentSessionId) ? (
              <option value="">{sessionTitle}</option>
            ) : null}
            {sessions.slice(0, 20).map((session) => (
              <option key={session.id} value={session.id}>{threadLabel(session)}</option>
            ))}
          </select>
        </label>
        {quietActivity ? (
          <div className="cockpit-dock-activity cockpit-dock-activity--quiet" role="status" aria-live="polite" data-testid="cockpit-seraph-activity" title={`${activity.label}: ${activity.detail}`}>
            <span className="cockpit-status-dot cockpit-status-dot--ok" aria-hidden="true" />
            <span className="cockpit-dock-activity-label">Seraph is ready</span>
            <span className="sr-only">{`${activity.label}: ${activity.detail}`}</span>
          </div>
        ) : (
          <div className={`cockpit-dock-activity cockpit-dock-activity--${activity.tone}`} role="status" aria-live="polite" data-testid="cockpit-seraph-activity">
            <span className="cockpit-dock-activity-label">Seraph · {activity.label}</span>
            <span className="cockpit-dock-activity-detail">{activity.detail}</span>
          </div>
        )}
      </header>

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
            <OpenSettingsButton message={message} className="cockpit-dock-message-action" />
            {message.role === "approval" && onOpenApprovals ? (
              <button
                type="button"
                className="cockpit-dock-message-action"
                onClick={() => onOpenApprovals(message.approvalId)}
              >
                Review approval
              </button>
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
                <button key={prompt} type="button" className="cockpit-dock-starter" onClick={() => fillComposer(prompt)}>
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        ) : null}
      </div>

      <form className="cockpit-composer" onSubmit={onSubmit}>
        <div className="cockpit-composer-row">
          <label className="cockpit-visually-hidden" htmlFor="cockpit-composer-input">Message Seraph</label>
          <textarea
            id="cockpit-composer-input"
            ref={inputRef}
            rows={1}
            value={composerValue}
            onChange={(event) => onComposerChange(event.target.value)}
            onKeyDown={handleComposerKeyDown}
            onCompositionStart={() => { composing.current = true; }}
            onCompositionEnd={() => { composing.current = false; }}
            onBlur={() => { composing.current = false; }}
            placeholder={placeholder}
            className="cockpit-input cockpit-composer-field"
            disabled={isAgentBusy}
            autoComplete="off"
            aria-describedby="cockpit-composer-hint"
          />
          <button type="submit" className="cockpit-send" disabled={submitDisabled}>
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
          </button>
        </div>
        <p id="cockpit-composer-hint" className="cockpit-composer-hint">Enter to send · Shift+Enter for a new line</p>
      </form>
    </aside>
  );
}
