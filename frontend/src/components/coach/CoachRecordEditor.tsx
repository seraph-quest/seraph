import { useState } from "react";

import type { CoachKind, CoachRecord, CoachRecordView } from "../../lib/coachContracts";
import { Button, Field, Input, Select, Textarea } from "../ui";

export const COACH_KINDS = {
  pain: "Pains",
  issue: "Issues",
  principle: "Principles",
  decision: "Decisions",
  self_image: "Self-images",
  win: "Wins",
} as const;

const statuses: Record<CoachKind, string[]> = {
  pain: ["unreflected", "reflected"],
  issue: ["open", "diagnosed", "fixing", "verified"],
  principle: ["active", "revise", "retired"],
  decision: ["open", "reviewed"],
  self_image: ["forming", "living", "retired"],
  win: ["logged"],
};

export function objectFields(text: string): Record<string, unknown> {
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

export function labelFor(record: CoachRecord) {
  return record.type === "goal" ? "Goal" : COACH_KINDS[record.type];
}

const FIELD_LABELS: Record<string, string> = {
  trigger: "Trigger", then: "Response", if: "Situation", note: "Note", details: "Details", prediction: "Prediction",
  confidence: "Confidence", confidence_pct: "Confidence", intensity: "Intensity", lesson: "Lesson", outcome: "Outcome",
};

export function fieldLabel(name: string): string {
  return FIELD_LABELS[name] ?? name.replace(/_/g, " ");
}

export function showValue(value: unknown): string {
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (value === null || typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function RecordEditor({
  view, busy, onClose, onSave, onKeep, onTrash, onOutcome, onThread, onStart,
}: {
  view: CoachRecordView;
  busy: boolean;
  onClose: () => void;
  onSave: (title: string, status: string, data: Record<string, unknown>) => void;
  onKeep: () => void;
  onTrash: (discard: boolean) => void;
  onOutcome: (worked: boolean) => void;
  onThread: () => void;
  onStart?: () => void;
}) {
  const { record } = view;
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(record.title);
  const [status, setStatus] = useState(record.status);
  const [data, setData] = useState(() => objectFields(record.data));
  const fields = Object.entries(data).filter(([, value]) => value !== null);
  const canEdit = record.type !== "goal";
  const draft = record.confirmed === 0;
  return (
    <section className="coach-detail" aria-label="Record details">
      <div className="coach-row coach-row--split">
        <h3>{record.title}</h3>
        <Button size="compact" variant="quiet" onClick={onClose}>Close record</Button>
      </div>
      <p className="coach-muted">{labelFor(record)} · {draft ? "Draft" : record.status}</p>
      {editing && canEdit ? (
        <form className="coach-form" onSubmit={(event) => {
          event.preventDefault();
          if (!busy && title.trim()) onSave(title.trim(), status, data);
        }}>
          <Field label="Title"><Input required maxLength={2048} value={title} onChange={(event) => setTitle(event.target.value)} /></Field>
          <Field label="Status"><Select value={status} onChange={(event) => setStatus(event.target.value)}>
            {[...new Set([status, ...statuses[record.type as CoachKind]])].map((item) => <option key={item}>{item}</option>)}
          </Select></Field>
          {fields.map(([name, value]) => {
            const label = fieldLabel(name);
            if (typeof value === "string") return <Field key={name} label={label}>
              <Textarea rows={2} maxLength={8192} value={value}
                onChange={(event) => setData(current => ({ ...current, [name]: event.target.value }))} />
            </Field>;
            if (typeof value === "number") return <Field key={name} label={label}>
              <Input type="number" step="any" value={value} onChange={(event) => {
                if (Number.isFinite(event.target.valueAsNumber)) setData(current => ({ ...current, [name]: event.target.valueAsNumber }));
              }} />
            </Field>;
            return <p key={name}><strong>{label}</strong> {showValue(value)}</p>;
          })}
          <div className="coach-row">
            <Button type="submit" variant="primary" disabled={busy}>Save changes</Button>
            <Button onClick={() => { setEditing(false); setTitle(record.title); setStatus(record.status); setData(objectFields(record.data)); }}>Cancel</Button>
          </div>
        </form>
      ) : (
        <>
          {fields.length > 0 && <dl className="coach-fields">
            {fields.map(([name, value]) => <div key={name}>
              <dt>{fieldLabel(name)}</dt><dd>{showValue(value)}</dd>
            </div>)}
          </dl>}
          {record.due_at !== null && <p className="coach-muted">Due {new Date(record.due_at).toLocaleDateString()}</p>}
          <div className="coach-row">
            {draft && <Button variant="primary" disabled={busy} onClick={onKeep}>Keep</Button>}
            {canEdit && <Button disabled={busy} onClick={() => setEditing(true)}>Edit</Button>}
            {onStart && <Button disabled={busy} onClick={onStart}>Start a conversation</Button>}
            {(canEdit || record.thread_id) && <Button disabled={busy} onClick={onThread}>
              {record.thread_id ? "Open conversation" : "Conversations about record"}
            </Button>}
            <Button variant="quiet" disabled={busy} onClick={() => onTrash(draft)}>{draft ? "Discard" : "Move to Trash"}</Button>
          </div>
          {record.type === "principle" && !draft && <div className="coach-row">
            <span>Did this help?</span>
            <Button size="compact" disabled={busy} onClick={() => onOutcome(true)}>It helped</Button>
            <Button size="compact" disabled={busy} onClick={() => onOutcome(false)}>It didn’t help</Button>
          </div>}
        </>
      )}
    </section>
  );
}
