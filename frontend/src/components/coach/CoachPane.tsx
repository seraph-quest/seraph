import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";

import {
  COACH_KINDS, CoachRequestError, coachJournal, type CoachJournalService, type CoachKind,
  type CoachRecord, type CoachRecordView, type CoachTrashItem, type CoachTrashSnapshot,
} from "../../lib/coachJournal";
import { Button, Field, Input, LoadState, Select, Textarea } from "../ui";
import { calendarDay, coachAgenda, coachGrid, COACH_EXERCISES, MANUAL_EXERCISES, offsetDay } from "./coachProgress";
import { useCoachRead } from "./useCoachRead";
import { CoachWorkEvidence } from "./CoachWorkEvidence";
import "./CoachPane.css";

type View = "home" | "journal" | "conversations" | "progress" | "trash";

const views: { id: View; title: string }[] = [
  { id: "home", title: "Home" },
  { id: "journal", title: "Journal" },
  { id: "conversations", title: "Conversations" },
  { id: "progress", title: "Where you are" },
  { id: "trash", title: "Trash" },
];

const statuses: Record<CoachKind, string[]> = {
  pain: ["unreflected", "reflected"],
  issue: ["open", "diagnosed", "fixing", "verified"],
  principle: ["active", "revise", "retired"],
  decision: ["open", "reviewed"],
  self_image: ["forming", "living", "retired"],
  win: ["logged"],
};

function objectFields(text: string): Record<string, unknown> {
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

function labelFor(record: CoachRecord) {
  return record.type === "goal" ? "Goal" : COACH_KINDS[record.type];
}

function restoreCopy(error: unknown) {
  if (error instanceof CoachRequestError && error.status === 503) return "Coach is unavailable. Reopen this section after checking its status.";
  if (error instanceof CoachRequestError && error.status === 409) return "The journal changed. Reload the current entry and try again.";
  if (error instanceof CoachRequestError && error.status === 403) return "Your current session cannot access this entry.";
  return "The journal request failed. Try again.";
}

type ReadMessages = { id: string | null; role: string; text: string; records: string[] };

function readMessages(raw: string): ReadMessages[] {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.flatMap((message: unknown) => {
      if (!message || typeof message !== "object") return [];
      const value = message as { id?: unknown; role?: string; content?: string; parts?: Array<{ type?: string; text?: string; output?: unknown }> };
      if (value.role !== "user" && value.role !== "assistant") return [];
      const parts = Array.isArray(value.parts) ? value.parts : [];
      const text = typeof value.content === "string" ? value.content
        : parts.flatMap(part => part?.type === "text" && typeof part.text === "string" ? [part.text] : []).join("\n");
      const records = parts.flatMap((part) => {
        if (!part?.type?.startsWith("tool-") || !part.output || typeof part.output !== "object") return [];
        const output = part.output as { recordId?: unknown; record?: { id?: unknown } };
        const id = output.recordId ?? output.record?.id;
        return typeof id === "string" && id.length <= 128 ? [id] : [];
      });
      return text || records.length ? [{ id: typeof value.id === "string" ? value.id : null, role: value.role, text, records }] : [];
    });
  } catch {
    return [];
  }
}

const FIELD_LABELS: Record<string, string> = {
  trigger: "Trigger", then: "Response", if: "Situation", note: "Note", details: "Details", prediction: "Prediction",
  confidence: "Confidence", confidence_pct: "Confidence", intensity: "Intensity", lesson: "Lesson", outcome: "Outcome",
};

function showValue(value: unknown): string {
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (value === null || typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function RecordEditor({
  view, busy, onClose, onSave, onKeep, onTrash, onOutcome, onThread,
}: {
  view: CoachRecordView;
  busy: boolean;
  onClose: () => void;
  onSave: (title: string, status: string, data: Record<string, unknown>) => void;
  onKeep: () => void;
  onTrash: (discard: boolean) => void;
  onOutcome: (worked: boolean) => void;
  onThread: () => void;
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
            const label = FIELD_LABELS[name] ?? name.replace(/_/g, " ");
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
              <dt>{FIELD_LABELS[name] ?? name.replace(/_/g, " ")}</dt><dd>{showValue(value)}</dd>
            </div>)}
          </dl>}
          {record.due_at !== null && <p className="coach-muted">Due {new Date(record.due_at).toLocaleDateString()}</p>}
          <div className="coach-row">
            {draft && <Button variant="primary" disabled={busy} onClick={onKeep}>Keep</Button>}
            {canEdit && <Button disabled={busy} onClick={() => setEditing(true)}>Edit</Button>}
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

function TrashPanel({ snapshot, busy, onRestore, onDelete, onEmpty }: {
  snapshot: CoachTrashSnapshot;
  busy: boolean;
  onRestore: (item: CoachTrashItem) => void;
  onDelete: (item: CoachTrashItem) => void;
  onEmpty: () => void;
}) {
  return <section aria-label="Coach Trash" className="coach-view">
    <div className="coach-row coach-row--split">
      <h3>Trash</h3>
      <Button variant="danger" disabled={busy || !snapshot.total} onClick={onEmpty}>Empty Trash</Button>
    </div>
    {snapshot.total === 0 ? <p className="coach-muted">Trash is empty.</p> : (
      <ul className="coach-list">{snapshot.items.map((item) => <li key={`${item.collection}:${item.document.id}`} className="coach-row coach-row--split">
        <span>{item.document.title}</span>
        <div className="coach-row">
          <Button size="compact" disabled={busy} onClick={() => onRestore(item)}>Restore</Button>
          <Button size="compact" variant="quiet" disabled={busy} onClick={() => onDelete(item)}>Delete forever</Button>
        </div>
      </li>)}</ul>
    )}
  </section>;
}

type CoachPaneProps = {
  active: boolean;
  ownerKey: string;
  sessionKey?: string;
  timeZone?: string;
  recordId?: string | null;
  service?: CoachJournalService;
};

export function CoachPane({ active, ownerKey, sessionKey, timeZone, recordId, service = coachJournal }: CoachPaneProps) {
  return active ? <ActiveCoachPane key={sessionKey ?? ownerKey} ownerKey={ownerKey} timeZone={timeZone} recordId={recordId} service={service} /> : null;
}

function ActiveCoachPane({ ownerKey, timeZone, recordId, service }: Required<Pick<CoachPaneProps, "ownerKey" | "service">> & Pick<CoachPaneProps, "timeZone" | "recordId">) {
  const [view, setView] = useState<View>(recordId ? "journal" : "home");
  const [kind, setKind] = useState<CoachKind | "all" | "drafts">("all");
  const [selectedId, setSelectedId] = useState<string | null>(recordId ?? null);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [aboutRecord, setAboutRecord] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const today = calendarDay(now, timeZone);
  const storageKey = `seraph.coach.snooze.${encodeURIComponent(ownerKey)}`;
  const [snoozes, setSnoozes] = useState<Record<string, string>>(() => {
    try {
      return Object.fromEntries(Object.entries(objectFields(window.localStorage.getItem(storageKey) ?? "{}"))
        .filter((entry): entry is [string, string] => typeof entry[1] === "string" && entry[1] >= today));
    } catch { return {}; }
  });
  const [mutationError, setMutationError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [undo, setUndo] = useState<CoachTrashItem | null>(null);
  const [confirm, setConfirm] = useState<CoachTrashItem | { digest: string } | null>(null);
  const confirmAll = !!confirm && "digest" in confirm;
  const [busy, setBusy] = useState(false);
  const mutation = useRef<AbortController | null>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const focusSearch = useRef(false);

  useEffect(() => () => { mutation.current?.abort(); mutation.current = null; }, []);
  useEffect(() => {
    const updateTime = () => setNow(Date.now());
    window.addEventListener("focus", updateTime);
    document.addEventListener("visibilitychange", updateTime);
    return () => {
      window.removeEventListener("focus", updateTime);
      document.removeEventListener("visibilitychange", updateTime);
    };
  }, []);
  useEffect(() => {
    if (view === "journal" && focusSearch.current) {
      searchInput.current?.focus();
      focusSearch.current = false;
    }
  }, [view]);
  useEffect(() => {
    if (recordId) { setSelectedId(recordId); setView("journal"); }
  }, [recordId]);

  function reload() {
    setRefresh((current) => current + 1);
    setNow(Date.now());
  }

  const listRecords = useCallback((signal: AbortSignal) =>
    service.records(signal, view === "journal" && kind !== "all" && kind !== "drafts" ? kind : undefined, view === "journal" && kind === "drafts"),
  [kind, service, view]);
  const kept = useCoachRead(view === "home" || view === "journal" || view === "progress" ? listRecords : null, refresh);
  const listDrafts = useCallback((signal: AbortSignal) => service.records(signal, undefined, true), [service]);
  const drafts = useCoachRead(view === "home" ? listDrafts : null, refresh);
  const loadSearch = useCallback((signal: AbortSignal) => service.search(query, signal), [query, service]);
  const results = useCoachRead(view === "journal" && query ? loadSearch : null, refresh);
  const loadRecord = useCallback((signal: AbortSignal) => service.record(selectedId!, signal), [selectedId, service]);
  const selected = useCoachRead(selectedId ? loadRecord : null, refresh);
  const trash = useCoachRead(service.trash, refresh);
  const threads = useCoachRead(view === "conversations" ? service.threads : null, refresh);
  const loadThread = useCallback((signal: AbortSignal) => service.thread(threadId!, signal), [threadId, service]);
  const thread = useCoachRead(view === "conversations" && threadId ? loadThread : null, refresh);
  const listActivity = useCallback((signal: AbortSignal) => service.activity(offsetDay(today, -20), today, signal), [service, today]);
  const activity = useCoachRead(view === "home" || view === "progress" ? listActivity : null, refresh);
  const rhythm = useCoachRead(view === "progress" ? service.rhythm : null, refresh);

  function mutate<T>(run: (signal: AbortSignal) => Promise<T>, complete: (result: T) => void) {
    if (mutation.current) return;
    const controller = new AbortController();
    mutation.current = controller;
    setBusy(true);
    setMutationError(null);
    setNotice(null);
    void run(controller.signal).then(result => {
      if (controller.signal.aborted) return;
      complete(result);
      reload();
    }, (error: unknown) => {
      if (!controller.signal.aborted) setMutationError(restoreCopy(error));
    }).finally(() => {
      if (mutation.current === controller) { mutation.current = null; setBusy(false); }
    });
  }

  function go(next: View) {
    setView(next);
    setSelectedId(null);
    setThreadId(null);
    setAboutRecord(null);
    setConfirm(null);
    if (next !== "journal") { setSearch(""); setQuery(""); }
  }

  function openRecord(id: string) {
    setSelectedId(id);
    setConfirm(null);
  }

  function snooze(id: string) {
    const freshToday = calendarDay(Date.now(), timeZone);
    const next = { ...snoozes, [id]: freshToday };
    setSnoozes(next);
    try { window.localStorage.setItem(storageKey, JSON.stringify(next)); } catch { /* The current pane still honors the dismissal. */ }
    setNotice("Hidden until tomorrow.");
  }

  function restore(item: CoachTrashItem) {
    mutate(signal => service.restore(item, signal), () => { setUndo(null); setNotice("Restored."); });
  }

  function keep(item: CoachRecordView) {
    mutate(signal => service.keep(item, signal), () => { setNotice("Draft kept."); });
  }

  function move(collection: "records" | "threads", id: string, discard = false) {
    mutate(signal => service.move(collection, id, signal, discard), (item) => {
      setUndo(item);
      setSelectedId(null);
      if (collection === "threads") setThreadId(null);
    });
  }

  function handleKeys(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      if (confirm) setConfirm(null);
      else if (selectedId) setSelectedId(null);
      else if (threadId) setThreadId(null);
      else if (query || search) { setQuery(""); setSearch(""); }
      return;
    }
    const target = event.target as Element;
    const editing = target.closest("input,textarea,select,[contenteditable=true]");
    if (event.key === "/" && !editing && !event.metaKey && !event.ctrlKey) {
      event.preventDefault();
      if (view === "journal") searchInput.current?.focus();
      else { focusSearch.current = true; go("journal"); }
      return;
    }
    if (!editing && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "z" && undo) {
      event.preventDefault();
      restore(undo);
    }
    if (!editing && (event.metaKey || event.ctrlKey) && event.key === "Enter") {
      const current = selected.value?.record.confirmed === 0 ? selected.value : drafts.value?.[0];
      if (current) { event.preventDefault(); keep(current); }
    }
  }

  const agenda = kept.value && drafts.value && activity.value ? coachAgenda(kept.value, drafts.value, activity.value, now, timeZone)
    .filter(({ id }) => snoozes[id] !== today) : [];
  const grid = kept.value && activity.value && rhythm.value ? coachGrid(today, activity.value, rhythm.value, kept.value, now, timeZone) : null;
  const next = grid?.rows.find(({ cells }) => ["Due", "Missed"].includes(cells[cells.length - 1]));
  const journalList = query ? results : kept;
  const journalRecords = query
    ? results.value?.filter((item) => (kind === "all" || kind === "drafts" || item.type === kind)
      && item.confirmed === (kind === "drafts" ? 0 : 1))
    : kept.value?.map(({ record }) => record);

  return (
    <section className="coach-pane" aria-label="Coach" onKeyDown={handleKeys} tabIndex={0}>
      <div className="coach-heading">
        <h2>Coach</h2>
        <nav className="coach-tabs" aria-label="Coach pages">
          {views.filter(({ id }) => id !== "trash" || (trash.value?.total ?? 0) > 0 || view === "trash")
            .map(({ id, title }) => <Button key={id} size="compact" variant={view === id ? "primary" : "quiet"}
              aria-current={view === id ? "page" : undefined} onClick={() => go(id)}>{title}</Button>)}
        </nav>
      </div>
      {mutationError && <p role="alert" className="coach-alert">{mutationError}</p>}
      {notice && <p role="status" className="coach-muted">{notice}</p>}
      {undo && <div className="coach-toast">
        <span role="status">Moved to Trash.</span>
        <Button size="compact" disabled={busy} onClick={() => restore(undo)}>Undo</Button>
        <Button size="compact" variant="quiet" aria-label="Dismiss Undo" onClick={() => setUndo(null)}>Dismiss</Button>
      </div>}

      {view === "home" && <section className="coach-view" aria-label="Coach home">
        <h3>Ready to review</h3>
        <LoadState state={[kept, drafts, activity].some(item => item.status === "error") ? "error"
          : agenda.length ? "ready" : kept.value && drafts.value && activity.value ? "empty" : "loading"}
          empty="Nothing is waiting right now." onRetry={reload} error="Couldn’t load what’s ready to review.">
          <ul className="coach-list">{agenda.map(item => (
            <li className="coach-row coach-row--split" key={item.id}>
              <div><strong>{item.title}</strong><p className="coach-muted">{item.action}</p></div>
              <div className="coach-row">
                {item.recordId && <Button size="compact" onClick={() => openRecord(item.recordId!)}>{item.action}</Button>}
                <Button size="compact" variant="quiet" onClick={() => snooze(item.id)}>Hide until tomorrow</Button>
              </div>
            </li>
          ))}</ul>
        </LoadState>
        <p className="coach-muted">New Coach conversations need a verified model connection.</p>
      </section>}

      {view === "journal" && <section className="coach-view" aria-label="Coach journal">
        <form className="coach-row coach-search" onSubmit={(event: FormEvent) => { event.preventDefault(); setQuery(search.trim()); }}>
          <Field label="Search journal" hideLabel><Input ref={searchInput} type="search" value={search} maxLength={512} placeholder="Search journal"
            onChange={(event) => { setSearch(event.target.value); if (!event.target.value) setQuery(""); }} /></Field>
          <Button type="submit">Search</Button>
        </form>
        <nav className="coach-tabs" aria-label="Journal kinds">
          {([["all", "All"], ...Object.entries(COACH_KINDS), ["drafts", "Drafts"]] as Array<[typeof kind, string]>)
            .map(([id, label]) => <Button key={id} size="compact" variant={kind === id ? "primary" : "quiet"} aria-pressed={kind === id}
              onClick={() => { setKind(id); setSelectedId(null); }}>{label}</Button>)}
        </nav>
        <LoadState state={journalList.status === "ready" && !journalRecords?.length ? "empty" : journalList.status}
          empty={query ? "No matching records." : "No records here yet."}
          error="Couldn’t load journal records." onRetry={reload}>
          <ul className="coach-list">{journalRecords?.map(record => (
            <li key={record.id}>
              <button type="button" className="coach-record-link" aria-label={`${record.title} ${labelFor(record)}`} aria-current={selectedId === record.id ? "true" : undefined} onClick={() => openRecord(record.id)}>
                <span>{record.title}</span><span className="coach-muted">{labelFor(record)}</span>
              </button>
            </li>
          ))}</ul>
        </LoadState>
      </section>}

      {view === "conversations" && <section className="coach-view" aria-label="Coach conversations">
        <h3>{aboutRecord ? "Conversations about this record" : "Conversations"}</h3>
        <LoadState state={threads.status === "ready" && !threads.value?.some(item => !aboutRecord || item.about_record === aboutRecord)
          ? "empty" : threads.status} empty="No saved conversations." onRetry={reload} error="Couldn’t load Coach conversations.">
          <ul className="coach-list">{threads.value?.filter(item => !aboutRecord || item.about_record === aboutRecord).map(item => (
            <li key={item.id}><button type="button" className="coach-record-link" onClick={() => setThreadId(item.id)}>
              <span>{item.title}</span>
            </button></li>
          ))}</ul>
        </LoadState>
        {threadId && <LoadState state={thread.status} onRetry={reload} error="Couldn’t open this conversation.">
          {thread.value && <section className="coach-detail" aria-label={thread.value.title}>
            <div className="coach-row coach-row--split"><h3>{thread.value.title}</h3>
              <Button size="compact" disabled={busy} onClick={() => move("threads", threadId)}>Move to Trash</Button>
            </div>
            <ol className="coach-transcript">
              {readMessages(thread.value.messages).map((message, index) => <li key={index}>
                <strong>{message.role === "user" ? "You" : "Coach"}</strong>
                {message.text && <p>{message.text}</p>}
                {message.role === "assistant" && message.id && (
                  <CoachWorkEvidence evidence={thread.value?.work_evidence?.[message.id]} />
                )}
                {message.records.map(id => <Button key={id} size="compact" onClick={() => openRecord(id)}>Open journal record</Button>)}
              </li>)}
            </ol>
          </section>}
        </LoadState>}
      </section>}

      {view === "progress" && <section className="coach-view" aria-label="Where you are">
        <h3>Where you are</h3>
        <LoadState state={[kept, activity, rhythm].some(item => item.status === "error") ? "error" : grid ? "ready" : "loading"}
          error="Couldn’t load your exercise history." onRetry={reload}>
          {grid && <>
            <p>{next ? `Next: ${next.label}` : "Nothing due today."}</p>
            <div className="coach-grid-scroll" tabIndex={0} role="region" aria-label="Seven-day exercise history">
              <table className="coach-grid">
                <thead><tr><th scope="col">Exercise</th>{grid.days.map(day => <th scope="col" key={day}>
                  {new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", timeZone: "UTC" })
                    .format(new Date(`${day}T00:00:00Z`))}
                </th>)}</tr></thead>
                <tbody>{grid.rows.map(({ id, label, cells }) => <tr key={id}><th scope="row">{label}</th>
                  {cells.map((cell, index) => <td data-state={cell} key={grid.days[index]}>{cell}</td>)}
                </tr>)}</tbody>
              </table>
            </div>
          </>}
        </LoadState>
        <h3>Exercises</h3>
        <ul className="coach-list">{COACH_EXERCISES.map(([id, label, description, book]) => <li className="coach-row coach-row--split" key={id}>
          <div><strong>{label}</strong><p className="coach-muted">{book} · {description}</p></div>
          {MANUAL_EXERCISES.has(id) && <Button size="compact" disabled={busy}
            onClick={() => mutate(signal => service.done(id, signal), () => setNotice("Exercise recorded."))}>I did it</Button>}
        </li>)}</ul>
      </section>}

      {view === "trash" && <LoadState state={trash.status} error="Couldn’t load Trash." onRetry={reload}>
        {trash.value && <TrashPanel snapshot={trash.value} busy={busy} onRestore={restore} onDelete={setConfirm} onEmpty={() => setConfirm({ digest: trash.value.confirmation_digest })} />}
      </LoadState>}

      {selectedId && <LoadState state={selected.status} error="Couldn’t open this record." onRetry={reload}>
        {selected.value && <RecordEditor key={`${selected.value.record.id}:${selected.value.revision}`}
          view={selected.value} busy={busy} onClose={() => setSelectedId(null)} onKeep={() => keep(selected.value)}
          onSave={(title, status, data) => mutate(signal => service.save(selected.value, title, status, data, selected.value.record.due_at, signal), () => setNotice("Record saved."))}
          onTrash={(discard) => move("records", selected.value.record.id, discard)}
          onOutcome={(worked) => mutate(signal => service.outcome(selected.value.record.id, worked, signal), () => setNotice("Outcome recorded."))}
          onThread={() => { go("conversations"); setThreadId(selected.value.record.thread_id); setAboutRecord(selected.value.record.id); }} />}
      </LoadState>}

      {confirm && <div className="coach-detail" role="alertdialog" aria-modal="false" aria-labelledby="coach-delete-confirm">
        <h3 id="coach-delete-confirm">{confirmAll ? "Empty Trash?" : "Delete this entry forever?"}</h3>
        <p>This cannot be undone.</p>
        <div className="coach-row">
          <Button autoFocus onClick={() => setConfirm(null)}>Cancel</Button>
          <Button variant="danger" disabled={busy || !trash.value} onClick={() => {
            if (!trash.value) return;
            if ("digest" in confirm) mutate(signal => service.empty(confirm.digest, signal), () => { setConfirm(null); setUndo(null); });
            else mutate(signal => service.delete(confirm, signal), () => { setConfirm(null); if (undo?.document.id === confirm.document.id) setUndo(null); });
          }}>{confirmAll ? "Empty Trash" : "Delete forever"}</Button>
        </div>
      </div>}
    </section>
  );
}
