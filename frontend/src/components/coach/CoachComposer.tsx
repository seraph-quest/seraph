import { useEffect, useRef, useState, type FormEvent } from "react";

import { CoachRequestError, type CoachConversationService } from "../../lib/coachClient";
import type { CoachConversationStatus, CoachRecordView, CoachTurnRequest, CoachTurnResult } from "../../lib/coachContracts";
import { Button, Field, Select, Textarea } from "../ui";

type Props = {
  service: CoachConversationService;
  status?: CoachConversationStatus;
  thread?: { id: string; revision: number };
  cue?: { text: string; key: number; about?: { id: string; revision: number } };
  manualPain?: (text: string, intensity: number, signal: AbortSignal) => Promise<CoachRecordView>;
  onTurn: (result: CoachTurnResult) => void;
  onPain?: (record: CoachRecordView) => void;
  blockedByProposal?: boolean;
};

const REFLECTION_DELAY_MS = 24 * 60 * 60 * 1000;
const NEAR_ATTESTATION_REQUIRED = "coach_near_attestation_required";
const NEAR_ATTESTATION_COPY = "The sealed model needs verification before Coach can send messages.";
export const painReflectionDue = () => Date.now() + REFLECTION_DELAY_MS;

export function CoachComposer({ service, status, thread, cue, manualPain, onTurn, onPain, blockedByProposal = false }: Props) {
  const [text, setText] = useState(cue?.text ?? "");
  const [pain, setPain] = useState(false);
  const [intensity, setIntensity] = useState(5);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<CoachTurnRequest | null>(null);
  const request = useRef<AbortController | null>(null);
  const form = useRef<HTMLFormElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const available = status?.available === true;
  const canWrite = pain ? !!manualPain : available && !blockedByProposal;
  const limit = pain ? 2048 : 12000;

  useEffect(() => {
    if (cue) {
      setText(cue.text);
      input.current?.focus();
    }
  }, [cue]);
  useEffect(() => () => { request.current?.abort(); request.current = null; }, []);

  function submit(event: FormEvent) {
    event.preventDefault();
    const message = text.trim();
    if (!canWrite || !message || message.length > limit || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError(null);
    async function run() {
      try {
        if (pain && manualPain) {
          const value = await manualPain(message, intensity, controller.signal);
          if (!controller.signal.aborted) onPain?.(value);
        } else {
          const turn: CoachTurnRequest = pending ?? {
            thread_id: thread?.id ?? crypto.randomUUID(),
            message_id: crypto.randomUUID(),
            expected_revision: thread?.revision ?? 0,
            text: message,
            ...(!thread && cue?.about ? { about_record_id: cue.about.id, about_record_revision: cue.about.revision } : {}),
          };
          setPending(turn);
          const result = await service.send(turn, controller.signal);
          if (!controller.signal.aborted) onTurn(result);
        }
        if (!controller.signal.aborted) {
          setText("");
          setPending(null);
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof CoachRequestError && error.status === 409) {
          setPending(null);
          setError("This conversation changed. Reopen it before sending again.");
        } else if (error instanceof CoachRequestError && error.status === 503) {
          setError(error.code === NEAR_ATTESTATION_REQUIRED ? NEAR_ATTESTATION_COPY
            : "The verified Coach connection is unavailable. Try again when it is ready.");
        } else {
          setError(pain ? "Couldn’t confirm the pain was logged. Check the journal before trying again." : "Couldn’t send the message. Retry sends the same turn.");
        }
      } finally {
        if (request.current === controller) { request.current = null; setBusy(false); }
      }
    }
    void run();
  }

  return <form className="coach-form" ref={form} onSubmit={submit}>
    <Field label={pain ? "What happened?" : "Message Coach"}>
      <Textarea ref={input} rows={3} value={text} maxLength={limit} readOnly={busy || !canWrite}
        placeholder={pain ? "Write down what happened." : "What would you like to work through?"}
        onChange={(event) => {
          setText(event.target.value);
          setPending(null);
        }}
        onKeyDown={(event) => {
          // As in Keel, Esc leaves the pain scale before it closes anything else.
          if (event.key === "Escape" && pain && !busy) {
            event.preventDefault();
            event.stopPropagation();
            setPain(false);
            setError(null);
            setPending(null);
            return;
          }
          if (event.key !== "Enter" || event.shiftKey || event.metaKey || event.ctrlKey || event.nativeEvent.isComposing) return;
          event.preventDefault();
          form.current?.requestSubmit();
        }} />
    </Field>
    {pain && <Field label="Intensity">
      <Select value={intensity} disabled={busy} onChange={(event) => setIntensity(Number(event.target.value))}>
        {Array.from({ length: 10 }, (_, index) => index + 1).map((value) => <option key={value} value={value}>{value} / 10</option>)}
      </Select>
    </Field>}
    <div className="coach-row">
      <Button type="submit" variant="primary" disabled={!canWrite || !text.trim() || busy}>
        {busy ? "Working…" : pain ? "Log pain" : pending ? "Retry message" : "Send message"}
      </Button>
      {manualPain && <Button variant="quiet" disabled={busy} aria-pressed={pain} onClick={() => {
        setPain(!pain);
        setError(null);
        setPending(null);
        input.current?.focus();
      }}>Pain</Button>}
    </div>
    {!available && !pain && <p className="coach-muted">
      {status?.reason === NEAR_ATTESTATION_REQUIRED ? NEAR_ATTESTATION_COPY
        : "Coach can’t send messages until a permitted model connection is ready."}
    </p>}
    {blockedByProposal && <p className="coach-muted">Save or dismiss the suggested entry before continuing.</p>}
    {error && <p className="coach-alert" role="alert">{error}</p>}
  </form>;
}
