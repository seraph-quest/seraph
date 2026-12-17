import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";

import {
  CoachRequestError,
  coachConversation,
  coachJournal,
  type CoachConversationService,
  type CoachJournalService,
} from "../../lib/coachClient";
import type { CoachRecordView, CoachTurnRequest, CoachTurnResult } from "../../lib/coachContracts";
import { useCoachDockStore, type CoachCueAbout } from "../../stores/coachDockStore";
import {
  NEAR_ATTESTATION_COPY,
  NEAR_ATTESTATION_REQUIRED,
  painReflectionDue,
  readCoachMessages,
} from "../coach/coachHelpers";
import { fieldLabel, showValue } from "../coach/CoachRecordEditor";
import { useCoachRead } from "../coach/useCoachRead";
import { Button, Field, LoadState, Select, Textarea } from "../ui";

export const COACH_STARTER_PROMPTS = [
  "Something bothered me today and I want to unpack it.",
  "Help me think through a decision.",
  "Let’s do my weekly review.",
] as const;

export interface CoachDockPanelProps {
  service?: CoachJournalService;
  conversation?: CoachConversationService;
  active?: boolean;
  onOpenCoachRecord?: (recordId: string) => void;
}

function journalErrorCopy(error: unknown): string {
  if (error instanceof CoachRequestError && error.status === 503) {
    return "Coach is unavailable. Try again after checking its status.";
  }
  if (error instanceof CoachRequestError && error.status === 409) {
    return "The journal changed. Reload and try again.";
  }
  if (error instanceof CoachRequestError && error.status === 403) {
    return "Your current session cannot access this entry.";
  }
  return "The journal request failed. Try again.";
}

function privacyLabel(status: { available: boolean; reason: string | null; privacy: string } | undefined): string {
  if (!status) return "Checking Coach connection…";
  if (status.privacy === "own_server") return "Your model server";
  if (status.reason === NEAR_ATTESTATION_REQUIRED) return "Sealed model verification unavailable";
  return status.reason ? `Coach unavailable (${status.reason})` : "Coach unavailable";
}

/**
 * Coach conversation panel rendered inside the unified CockpitConversationDock
 * when the operator selects Coach mode.
 */
export function CoachDockPanel({
  service = coachJournal,
  conversation = coachConversation,
  active = true,
  onOpenCoachRecord,
}: CoachDockPanelProps) {
  const activeThreadId = useCoachDockStore((s) => s.activeThreadId);
  const cue = useCoachDockStore((s) => s.cue);
  const latestTurn = useCoachDockStore((s) => s.latestTurn);
  const inlineRecord = useCoachDockStore((s) => s.inlineRecord);
  const journalVersion = useCoachDockStore((s) => s.journalVersion);

  const [refresh, setRefresh] = useState(0);
  const [text, setText] = useState(() => cue?.text ?? "");
  const [about, setAbout] = useState<CoachCueAbout | null>(() => cue?.about ?? null);
  const [pain, setPain] = useState(false);
  const [intensity, setIntensity] = useState(5);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pending, setPending] = useState<CoachTurnRequest | null>(null);

  const requestRef = useRef<AbortController | null>(null);
  const mutationRef = useRef<AbortController | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const feedRef = useRef<HTMLDivElement | null>(null);
  const prevThreadIdRef = useRef<string | null>(activeThreadId);

  const readRevision = refresh + journalVersion;
  const statusRead = useCoachRead(active ? conversation.status : null, readRevision);
  const threadsRead = useCoachRead(active ? service.threads : null, readRevision);
  const loadThread = useCallback(
    (signal: AbortSignal) => service.thread(activeThreadId!, signal),
    [activeThreadId, service],
  );
  const threadRead = useCoachRead(active && activeThreadId ? loadThread : null, readRevision);

  const status = statusRead.value;
  const available = status?.available === true;
  const blockedByProposal = !!latestTurn?.proposal && latestTurn.thread_id === activeThreadId;
  const threadReady = !activeThreadId || threadRead.value?.revision !== undefined;
  const canWrite = pain ? true : available && !blockedByProposal && threadReady;
  const limit = pain ? 2048 : 12000;

  useEffect(() => {
    if (prevThreadIdRef.current === activeThreadId) return;
    prevThreadIdRef.current = activeThreadId;
    if (requestRef.current) {
      requestRef.current.abort();
      requestRef.current = null;
      setBusy(false);
    }
    setPending(null);
    setError(null);
    setNotice(null);
    setAbout(null);
  }, [activeThreadId]);

  useEffect(() => {
    if (cue) {
      setText(cue.text);
      setAbout(cue.about ?? null);
      setPain(false);
      setPending(null);
      setError(null);
      inputRef.current?.focus();
    }
  }, [cue]);

  useEffect(() => () => {
    requestRef.current?.abort();
    requestRef.current = null;
    mutationRef.current?.abort();
    mutationRef.current = null;
  }, []);

  const messages = activeThreadId && threadRead.value ? readCoachMessages(threadRead.value.messages) : [];
  const lastMessageId = messages[messages.length - 1]?.id;

  useEffect(() => {
    const feed = feedRef.current;
    if (!feed || !active) return;
    feed.scrollTop = feed.scrollHeight;
  }, [active, activeThreadId, lastMessageId, latestTurn?.message_id, inlineRecord?.messageId]);

  function switchThread(nextThreadId: string | null) {
    setPending(null);
    setError(null);
    setNotice(null);
    setAbout(null);
    useCoachDockStore.getState().openCoachThread(nextThreadId);
  }

  function mutate<T>(run: (signal: AbortSignal) => Promise<T>, complete: (result: T) => void) {
    if (mutationRef.current) return;
    const controller = new AbortController();
    mutationRef.current = controller;
    setBusy(true);
    setError(null);
    setNotice(null);
    void run(controller.signal).then(
      (result) => {
        if (controller.signal.aborted) return;
        complete(result);
        useCoachDockStore.getState().bumpJournalVersion();
      },
      (err: unknown) => {
        if (!controller.signal.aborted) setError(journalErrorCopy(err));
      },
    ).finally(() => {
      if (mutationRef.current === controller) {
        mutationRef.current = null;
        setBusy(false);
      }
    });
  }

  function saveProposal(result: CoachTurnResult) {
    const proposal = result.proposal;
    if (!proposal) return;
    mutate(
      (signal) => conversation.confirm(proposal, signal),
      (record) => {
        const store = useCoachDockStore.getState();
        store.setInlineRecord({ messageId: `reply-${result.message_id}`, view: record });
        store.setLatestTurn({ ...result, proposal: null });
        setNotice(record.record.confirmed ? "Record saved." : "Draft saved.");
      },
    );
  }

  function keepDraft(view: CoachRecordView) {
    mutate(
      (signal) => service.keep(view, signal),
      (record) => {
        const store = useCoachDockStore.getState();
        const current = store.inlineRecord;
        if (current?.view.record.id === record.id) {
          store.setInlineRecord({
            ...current,
            view: { record, revision: current.view.revision + 1 },
          });
        }
        setNotice("Draft kept.");
      },
    );
  }

  function discardDraft(recordId: string) {
    mutate(
      (signal) => service.move("records", recordId, signal, true),
      () => {
        const store = useCoachDockStore.getState();
        if (store.inlineRecord?.view.record.id === recordId) {
          store.setInlineRecord(null);
        }
        setNotice("Draft discarded.");
      },
    );
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const message = text.trim();
    if (!canWrite || !message || message.length > limit || requestRef.current || mutationRef.current) return;

    const controller = new AbortController();
    requestRef.current = controller;
    setBusy(true);
    setError(null);
    setNotice(null);

    async function run() {
      try {
        const store = useCoachDockStore.getState();
        if (pain) {
          await service.logPain(message, intensity, painReflectionDue(), controller.signal);
          if (!controller.signal.aborted) {
            setText("");
            setPending(null);
            setNotice("Pain recorded for reflection.");
            store.bumpJournalVersion();
          }
          return;
        }

        const expectedRevision = activeThreadId ? (threadRead.value?.revision ?? 0) : 0;
        const turn: CoachTurnRequest = pending ?? {
          thread_id: activeThreadId ?? crypto.randomUUID(),
          message_id: crypto.randomUUID(),
          expected_revision: expectedRevision,
          text: message,
          ...(!activeThreadId && about
            ? { about_record_id: about.id, about_record_revision: about.revision }
            : {}),
        };
        setPending(turn);
        const result = await conversation.send(turn, controller.signal);
        if (!controller.signal.aborted) {
          if (requestRef.current === controller) {
            requestRef.current = null;
            setBusy(false);
          }
          setText("");
          setPending(null);
          setAbout(null);
          store.openCoachThread(result.thread_id);
          store.setLatestTurn(result);
          store.setInlineRecord(null);
          store.clearCue();
          store.bumpJournalVersion();
        }
      } catch (err) {
        if (controller.signal.aborted) return;
        if (err instanceof CoachRequestError && err.status === 409) {
          setPending(null);
          setError("This conversation changed. Reopen it before sending again.");
        } else if (err instanceof CoachRequestError && err.status === 503) {
          setError(
            err.code === NEAR_ATTESTATION_REQUIRED
              ? NEAR_ATTESTATION_COPY
              : "The verified Coach connection is unavailable. Try again when it is ready.",
          );
        } else {
          setError(
            pain
              ? "Couldn’t confirm the pain was logged. Check the journal before trying again."
              : "Couldn’t send the message. Retry sends the same turn.",
          );
        }
      } finally {
        if (requestRef.current === controller) {
          requestRef.current = null;
          setBusy(false);
        }
      }
    }

    void run();
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Escape" && pain && !busy) {
      event.preventDefault();
      event.stopPropagation();
      setPain(false);
      setError(null);
      setPending(null);
      return;
    }
    if (
      event.key !== "Enter"
      || event.shiftKey
      || event.altKey
      || event.metaKey
      || event.ctrlKey
      || event.nativeEvent.isComposing
    ) {
      return;
    }
    event.preventDefault();
    formRef.current?.requestSubmit();
  }

  function fillStarter(prompt: string) {
    setText(prompt);
    setPending(null);
    inputRef.current?.focus();
  }

  const threads = threadsRead.value ?? [];
  const hasSelectedThread = !activeThreadId || threads.some((item) => item.id === activeThreadId);

  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="coach-dock-panel">
      <div className="grid gap-2 border-b border-[var(--cockpit-border)] px-3.5 py-2.5">
        <div className="coach-row coach-row--split">
          <span className="coach-muted" data-testid="coach-dock-privacy">
            {privacyLabel(status)}
          </span>
          <Button size="compact" disabled={busy} onClick={() => switchThread(null)}>
            New thread
          </Button>
        </div>
        <Field label="Coach thread" hideLabel className="cockpit-dock-thread">
          <Select
            aria-label="Coach thread"
            value={activeThreadId ?? ""}
            disabled={busy}
            onChange={(event) => switchThread(event.target.value || null)}
          >
            <option value="">New Coach thread</option>
            {!hasSelectedThread && activeThreadId ? (
              <option value={activeThreadId}>{threadRead.value?.title ?? "Current Coach thread"}</option>
            ) : null}
            {threads.map((item) => (
              <option key={item.id} value={item.id}>
                {item.title}
              </option>
            ))}
          </Select>
        </Field>
      </div>

      {notice && (
        <p role="status" className="coach-muted px-3.5 pt-2">
          {notice}
        </p>
      )}

      <div className="cockpit-dock-feed retro-scrollbar" ref={feedRef} role="log" aria-label="Coach messages" tabIndex={0}>
        {activeThreadId ? (
          <LoadState
            state={threadRead.status}
            error="Couldn’t open this conversation."
            onRetry={() => setRefresh((current) => current + 1)}
          >
            {messages.map((message, index) => (
              <article
                key={message.id ?? index}
                className={`cockpit-dock-message ${message.role === "user" ? "cockpit-dock-message--user" : "cockpit-dock-message--agent"}`}
              >
                <div className="cockpit-dock-message-meta">
                  <span className="cockpit-dock-message-role">{message.role === "user" ? "You" : "Coach"}</span>
                </div>
                {message.text ? <div className="cockpit-dock-message-body">{message.text}</div> : null}
                {message.records
                  .filter((id) => id !== inlineRecord?.view.record.id)
                  .map((id) => (
                    <div key={id} className="coach-row coach-journal-reference">
                      <span>Journal record</span>
                      <Button size="compact" onClick={() => onOpenCoachRecord?.(id)}>
                        Open record
                      </Button>
                    </div>
                  ))}
                {message.id
                  && latestTurn?.thread_id === activeThreadId
                  && message.id === `reply-${latestTurn.message_id}`
                  && latestTurn.proposal ? (
                    <section className="coach-detail mt-2" aria-label="Suggested journal entry">
                      <p className="coach-muted">Suggested entry</p>
                      <h3>{latestTurn.proposal.record.title}</h3>
                      <dl className="coach-fields">
                        {Object.entries(latestTurn.proposal.record.data ?? {}).map(([field, value]) => (
                          <div key={field}>
                            <dt>{fieldLabel(field)}</dt>
                            <dd>{showValue(value)}</dd>
                          </div>
                        ))}
                      </dl>
                      <div className="coach-row">
                        <Button disabled={busy} onClick={() => saveProposal(latestTurn)}>
                          Save to journal
                        </Button>
                        <Button
                          variant="quiet"
                          disabled={busy}
                          onClick={() => useCoachDockStore.getState().setLatestTurn({ ...latestTurn, proposal: null })}
                        >
                          Dismiss suggestion
                        </Button>
                      </div>
                    </section>
                  ) : null}
                {message.id && inlineRecord?.messageId === message.id ? (
                  <section className="coach-detail mt-2" aria-label="Journal entry">
                    <h3>{inlineRecord.view.record.title}</h3>
                    <div className="coach-row">
                      {inlineRecord.view.record.confirmed === 0 ? (
                        <Button disabled={busy} onClick={() => keepDraft(inlineRecord.view)}>
                          Keep
                        </Button>
                      ) : null}
                      <Button disabled={busy} onClick={() => onOpenCoachRecord?.(inlineRecord.view.record.id)}>
                        Edit record
                      </Button>
                      {inlineRecord.view.record.confirmed === 0 ? (
                        <Button
                          disabled={busy}
                          variant="quiet"
                          onClick={() => discardDraft(inlineRecord.view.record.id)}
                        >
                          Discard
                        </Button>
                      ) : null}
                    </div>
                  </section>
                ) : null}
              </article>
            ))}
          </LoadState>
        ) : (
          <div className="cockpit-dock-empty">
            <p className="cockpit-dock-empty-title">Private Coach session</p>
            <p>Start in your own words, or choose one of these prompts.</p>
            <div className="cockpit-dock-starters" role="group" aria-label="Suggested Coach prompts">
              {COACH_STARTER_PROMPTS.map((prompt) => (
                <Button key={prompt} className="cockpit-dock-starter" onClick={() => fillStarter(prompt)}>
                  {prompt}
                </Button>
              ))}
            </div>
          </div>
        )}
      </div>

      <form className="cockpit-composer coach-form" ref={formRef} onSubmit={handleSubmit}>
        {about && !activeThreadId && !pain ? (
          <div className="coach-row" data-testid="coach-about-chip">
            <span className="ui-pill ui-pill--info">About: {about.title ?? about.id}</span>
            <Button
              size="compact"
              variant="quiet"
              aria-label="Remove attached record"
              onClick={() => {
                setAbout(null);
                setPending(null);
                useCoachDockStore.getState().clearCue();
              }}
            >
              ×
            </Button>
          </div>
        ) : null}
        <Field label={pain ? "What happened?" : "Message Coach"}>
          <Textarea
            ref={inputRef}
            rows={3}
            value={text}
            maxLength={limit}
            readOnly={busy || !canWrite}
            placeholder={pain ? "Write down what happened." : "What would you like to work through?"}
            onChange={(event) => {
              setText(event.target.value);
              setPending(null);
            }}
            onKeyDown={handleComposerKeyDown}
          />
        </Field>
        {pain ? (
          <Field label="Intensity">
            <Select
              value={intensity}
              disabled={busy}
              onChange={(event) => setIntensity(Number(event.target.value))}
            >
              {Array.from({ length: 10 }, (_, index) => index + 1).map((value) => (
                <option key={value} value={value}>
                  {value} / 10
                </option>
              ))}
            </Select>
          </Field>
        ) : null}
        <div className="coach-row">
          <Button type="submit" variant="primary" disabled={!canWrite || !text.trim() || busy}>
            {busy ? "Working…" : pain ? "Log pain" : pending ? "Retry message" : "Send message"}
          </Button>
          <Button
            variant="quiet"
            disabled={busy}
            aria-pressed={pain}
            onClick={() => {
              setPain((current) => !current);
              setError(null);
              setPending(null);
              inputRef.current?.focus();
            }}
          >
            Pain
          </Button>
        </div>
        {!available && !pain ? (
          <p className="coach-muted">
            {status?.reason === NEAR_ATTESTATION_REQUIRED
              ? NEAR_ATTESTATION_COPY
              : "Coach can’t send messages until a permitted model connection is ready."}
          </p>
        ) : null}
        {blockedByProposal ? (
          <p className="coach-muted">Save or dismiss the suggested entry before continuing.</p>
        ) : null}
        {error ? (
          <p className="coach-alert" role="alert">
            {error}
          </p>
        ) : null}
      </form>
    </div>
  );
}
