import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";

import {
  CoachRequestError, coachConversation, coachJournal, type CoachConversationService, type CoachJournalService,
} from "../../lib/coachClient";
import type { CoachKind, CoachRecordView, CoachTrashItem, CoachTrashSnapshot } from "../../lib/coachContracts";
import { useCoachDockStore } from "../../stores/coachDockStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import { Button, Field, Input, LoadState, Select, Textarea } from "../ui";
import { NEAR_ATTESTATION_COPY, NEAR_ATTESTATION_REQUIRED, painReflectionDue } from "./coachHelpers";
import { COACH_KINDS, RecordEditor, labelFor, objectFields } from "./CoachRecordEditor";
import { calendarDay, coachAgenda, coachGrid, COACH_EXERCISES, isManualExercise, offsetDay } from "./coachProgress";
import { useCoachRead } from "./useCoachRead";
import "./CoachPane.css";

type View = "home" | "journal" | "conversations" | "progress" | "trash";

const cellMarks: Record<string, string> = { Done: "✓", Due: "!", Missed: "×", Rest: "–", "–": "·" };

const views: { id: View; title: string }[] = [
  { id: "home", title: "Home" },
  { id: "journal", title: "Journal" },
  { id: "conversations", title: "Conversations" },
  { id: "progress", title: "Where you are" },
  { id: "trash", title: "Trash" },
];

function restoreCopy(error: unknown) {
  if (error instanceof CoachRequestError && error.status === 503) return "Coach is unavailable. Reopen this section after checking its status.";
  if (error instanceof CoachRequestError && error.status === 409) return "The journal changed. Reload the current entry and try again.";
  if (error instanceof CoachRequestError && error.status === 403) return "Your current session cannot access this entry.";
  return "The journal request failed. Try again.";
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
  conversation?: CoachConversationService;
  onOpenChatDock?: () => void;
};

export function CoachPane({ active, ownerKey, sessionKey, timeZone, recordId, service = coachJournal, conversation = coachConversation, onOpenChatDock }: CoachPaneProps) {
  return active ? <ActiveCoachPane key={sessionKey ?? ownerKey} ownerKey={ownerKey} timeZone={timeZone} recordId={recordId} service={service} conversation={conversation} onOpenChatDock={onOpenChatDock} /> : null;
}

function ActiveCoachPane({ ownerKey, timeZone, recordId, service, conversation, onOpenChatDock }: Required<Pick<CoachPaneProps, "ownerKey" | "service" | "conversation">> & Pick<CoachPaneProps, "timeZone" | "recordId" | "onOpenChatDock">) {
  const [view, setView] = useState<View>(recordId ? "journal" : "home");
  const [kind, setKind] = useState<CoachKind | "all" | "drafts">("all");
  const [selectedId, setSelectedId] = useState<string | null>(recordId ?? null);
  const [aboutRecord, setAboutRecord] = useState<string | null>(null);
  const [painOpen, setPainOpen] = useState(false);
  const [painText, setPainText] = useState("");
  const [painIntensity, setPainIntensity] = useState(5);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [refresh, setRefresh] = useState(0);
  const journalVersion = useCoachDockStore((s) => s.journalVersion);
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
  const [recoveryItem, setRecoveryItem] = useState<CoachTrashItem | null>(null);
  const [recoveryId, setRecoveryId] = useState("");
  const [confirm, setConfirm] = useState<CoachTrashItem | { digest: string } | null>(null);
  const confirmAll = !!confirm && "digest" in confirm;
  const [busy, setBusy] = useState(false);
  const mutation = useRef<AbortController | null>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const focusSearch = useRef(false);

  useEffect(() => () => { mutation.current?.abort(); mutation.current = null; }, []);
  useEffect(() => {
    const updateTime = () => setNow(Date.now());
    const tick = window.setInterval(updateTime, 60_000);
    window.addEventListener("focus", updateTime);
    document.addEventListener("visibilitychange", updateTime);
    return () => {
      window.clearInterval(tick);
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

  const readRevision = refresh + journalVersion;
  const listRecords = useCallback((signal: AbortSignal) =>
    service.records(signal, view === "journal" && kind !== "all" && kind !== "drafts" ? kind : undefined, view === "journal" && kind === "drafts"),
  [kind, service, view]);
  const kept = useCoachRead(view === "home" || view === "journal" || view === "progress" ? listRecords : null, readRevision);
  const listDrafts = useCallback((signal: AbortSignal) => service.records(signal, undefined, true), [service]);
  const drafts = useCoachRead(view === "home" ? listDrafts : null, readRevision);
  const loadSearch = useCallback((signal: AbortSignal) => service.search(query, signal), [query, service]);
  const results = useCoachRead(view === "journal" && query ? loadSearch : null, readRevision);
  const loadRecord = useCallback((signal: AbortSignal) => service.record(selectedId!, signal), [selectedId, service]);
  const selected = useCoachRead(selectedId ? loadRecord : null, readRevision);
  const trash = useCoachRead(service.trash, readRevision);
  const threads = useCoachRead(view === "conversations" ? service.threads : null, readRevision);
  const listActivity = useCallback((signal: AbortSignal) => service.activity(offsetDay(today, -20), today, signal), [service, today]);
  const activity = useCoachRead(view === "home" || view === "progress" ? listActivity : null, readRevision);
  const rhythm = useCoachRead(view === "progress" ? service.rhythm : null, readRevision);
  const connection = useCoachRead(conversation.status, readRevision);
  const status = connection.value;

  const openChatDock = useCallback(() => {
    if (onOpenChatDock) onOpenChatDock();
    else useCockpitLayoutStore.getState().setChatDockOpen(true);
  }, [onOpenChatDock]);

  function mutate<T>(run: (signal: AbortSignal) => Promise<T>, complete: (result: T) => void, failure?: (reason: unknown) => boolean) {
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
      useCoachDockStore.getState().bumpJournalVersion();
    }, (error: unknown) => {
      if (!controller.signal.aborted && !failure?.(error)) setMutationError(restoreCopy(error));
    }).finally(() => {
      if (mutation.current === controller) { mutation.current = null; setBusy(false); }
    });
  }

  function go(next: View) {
    setView(next);
    setSelectedId(null);
    setAboutRecord(null);
    setConfirm(null);
    setRecoveryItem(null);
    setRecoveryId("");
    if (next !== "journal") { setSearch(""); setQuery(""); }
  }

  function openRecord(id: string) {
    setSelectedId(id);
    setConfirm(null);
  }

  function snooze(id: string) {
    const freshToday = calendarDay(Date.now(), timeZone);
    const next = { ...Object.fromEntries(Object.entries(snoozes).filter(([, day]) => day >= freshToday)), [id]: freshToday };
    setSnoozes(next);
    try { window.localStorage.setItem(storageKey, JSON.stringify(next)); } catch { /* The current pane still honors the dismissal. */ }
    setNotice("Hidden until tomorrow.");
  }

  function restore(item: CoachTrashItem, receipt?: string) {
    mutate(signal => receipt ? service.restore(item, signal, receipt) : service.restore(item, signal), () => {
      setRecoveryItem(null);
      setRecoveryId("");
      setUndo(null);
      setNotice("Restored.");
    }, (error) => {
      if (!(error instanceof CoachRequestError)
        || (error.code !== "coach_goal_fresh_work_required" && error.code !== "coach_goal_fresh_work_not_current")) return false;
      setRecoveryItem(item);
      setMutationError(receipt ? "That recovery receipt can’t restore this Goal. Check the current recovery and try again." : null);
      return true;
    });
  }

  function keep(item: CoachRecordView) {
    mutate(signal => service.keep(item, signal), (record) => {
      const dockStore = useCoachDockStore.getState();
      if (dockStore.inlineRecord?.view.record.id === record.id) {
        dockStore.setInlineRecord({
          ...dockStore.inlineRecord,
          view: { record, revision: dockStore.inlineRecord.view.revision + 1 },
        });
      }
      setNotice("Draft kept.");
    });
  }

  function move(collection: "records" | "threads", id: string, discard = false) {
    mutate(signal => service.move(collection, id, signal, discard), (item) => {
      setUndo(item);
      setSelectedId(null);
      const dockStore = useCoachDockStore.getState();
      if (collection === "records" && dockStore.inlineRecord?.view.record.id === id) {
        dockStore.setInlineRecord(null);
      }
      if (collection === "threads" && dockStore.activeThreadId === id) {
        dockStore.openCoachThread(null);
      }
    });
  }

  function handleKeys(event: KeyboardEvent<HTMLElement>) {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      event.stopPropagation();
      window.dispatchEvent(new CustomEvent("seraph-cockpit-open-palette"));
      return;
    }
    if (event.key === "Escape") {
      if (confirm) setConfirm(null);
      else if (selectedId) setSelectedId(null);
      else if (recoveryItem) { setRecoveryItem(null); setRecoveryId(""); }
      else if (painOpen) setPainOpen(false);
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
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      const current = selected.value?.record.confirmed === 0 ? selected.value
        : drafts.value?.[0]
          ?? (view === "journal" && kind === "drafts" ? kept.value?.[0] : undefined);
      if (current) { event.preventDefault(); keep(current); }
    }
  }

  function startCoaching(text: string, record?: CoachRecordView) {
    useCoachDockStore.getState().startCoachCue(
      text,
      record ? { id: record.record.id, revision: record.revision, title: record.record.title } : undefined,
    );
    openChatDock();
  }

  function submitPain(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const message = painText.trim();
    if (!message || message.length > 2048) return;
    mutate(
      (signal) => service.logPain(message, painIntensity, painReflectionDue(), signal),
      () => {
        setPainText("");
        setPainOpen(false);
        setNotice("Pain recorded for reflection.");
      },
    );
  }

  const agenda = kept.value && drafts.value && activity.value ? coachAgenda(kept.value, drafts.value, activity.value, now, timeZone)
    .filter(({ id }) => snoozes[id] !== today) : [];
  const grid = kept.value && activity.value && rhythm.value ? coachGrid(today, activity.value, rhythm.value, kept.value, now, timeZone) : null;
  const next = grid?.next;
  const journalList = query ? results : kept;
  const journalRecords = query
    ? results.value?.filter((item) => (kind === "all" || kind === "drafts" || item.type === kind)
      && item.confirmed === (kind === "drafts" ? 0 : 1))
    : kept.value?.map(({ record }) => record);

  return (
    <section className="coach-pane" aria-label="Coach" onKeyDown={handleKeys} tabIndex={0}>
      <div className="coach-heading">
        <div className="coach-row coach-row--split">
          <h2>Coach</h2>
          <p className="coach-muted">{status?.privacy === "own_server" ? "Your model server"
            : "Sealed model verification unavailable"}</p>
        </div>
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
        <section className="coach-detail" aria-label="Coach in Chat">
          <h3>Coach in Chat</h3>
          <p className="coach-muted">
            {status?.available
              ? "Private Coach conversations now live in the persistent chat dock."
              : status?.reason === NEAR_ATTESTATION_REQUIRED
                ? NEAR_ATTESTATION_COPY
                : "Coach conversations wait for a permitted model connection. You can still log pain entries here offline."}
          </p>
          <div className="coach-row">
            <Button variant="primary" onClick={() => { useCoachDockStore.getState().setChatMode("coach"); openChatDock(); }}>
              Open Coach in Chat
            </Button>
            <Button variant="quiet" aria-expanded={painOpen} onClick={() => { setPainOpen((current) => !current); setMutationError(null); }}>
              Log pain
            </Button>
          </div>
          {painOpen && (
            <form className="coach-form" onSubmit={submitPain}>
              <Field label="What happened?">
                <Textarea
                  rows={2}
                  maxLength={2048}
                  value={painText}
                  placeholder="Write down what happened."
                  readOnly={busy}
                  onChange={(event) => setPainText(event.target.value)}
                />
              </Field>
              <Field label="Intensity">
                <Select value={painIntensity} disabled={busy} onChange={(event) => setPainIntensity(Number(event.target.value))}>
                  {Array.from({ length: 10 }, (_, index) => index + 1).map((value) => (
                    <option key={value} value={value}>{value} / 10</option>
                  ))}
                </Select>
              </Field>
              <div className="coach-row">
                <Button type="submit" variant="primary" disabled={busy || !painText.trim()}>Save pain</Button>
                <Button variant="quiet" disabled={busy} onClick={() => setPainOpen(false)}>Cancel</Button>
              </div>
            </form>
          )}
        </section>
        <h3>Ready to review</h3>
        <LoadState state={[kept, drafts, activity].some(item => item.status === "error") ? "error"
          : agenda.length ? "ready" : kept.value && drafts.value && activity.value ? "empty" : "loading"}
          empty="Nothing is waiting right now." onRetry={reload} error="Couldn’t load what’s ready to review.">
          <ul className="coach-list">{agenda.map(item => (
            <li className="coach-row coach-row--split" key={item.id}>
              <div><strong>{item.title}</strong><p className="coach-muted">{item.action}</p></div>
              <div className="coach-row">
                {item.recordId ? <Button size="compact" onClick={() => openRecord(item.recordId!)}>{item.action}</Button>
                  : status?.available && <Button size="compact" onClick={() => startCoaching("Let’s do my weekly review.")}>{item.action}</Button>}
                <Button size="compact" variant="quiet" onClick={() => snooze(item.id)}>Hide until tomorrow</Button>
              </div>
            </li>
          ))}</ul>
        </LoadState>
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
        <div className="coach-row coach-row--split">
          <h3>{aboutRecord ? "Conversations about this record" : "Conversations"}</h3>
          {aboutRecord && (
            <Button size="compact" variant="quiet" onClick={() => setAboutRecord(null)}>Show all conversations</Button>
          )}
        </div>
        <LoadState state={threads.status === "ready" && !threads.value?.some(item => !aboutRecord || item.about_record === aboutRecord)
          ? "empty" : threads.status} empty="No saved conversations." onRetry={reload} error="Couldn’t load Coach conversations.">
          <ul className="coach-list">{threads.value?.filter(item => !aboutRecord || item.about_record === aboutRecord).map(item => (
            <li key={item.id} className="coach-row coach-row--split">
              <button type="button" className="coach-record-link flex-1" onClick={() => { useCoachDockStore.getState().openCoachThread(item.id); openChatDock(); }}>
                <span>{item.title}</span>
              </button>
              <Button size="compact" variant="quiet" disabled={busy} onClick={() => move("threads", item.id)}>Move to Trash</Button>
            </li>
          ))}</ul>
        </LoadState>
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
                  {cells.map((cell, index) => <td data-state={cell} key={grid.days[index]}>
                    <span className="coach-grid-state">{cell}</span>
                    <span className="coach-grid-mark" aria-hidden="true">{cellMarks[cell]}</span>
                  </td>)}
                </tr>)}</tbody>
              </table>
            </div>
            <p className="coach-muted coach-grid-legend" aria-hidden="true">✓ Done · ! Due · × Missed · – Rest · · Nothing due</p>
          </>}
        </LoadState>
        <h3>Exercises</h3>
        <ul className="coach-list">{COACH_EXERCISES.map(([id, label, description, book]) => <li className="coach-row coach-row--split" key={id}>
          <div><strong>{label}</strong><p className="coach-muted">{book} · {description}</p></div>
          <div className="coach-row">
            {status?.available && <Button size="compact" onClick={() => startCoaching(`Help me with this exercise: ${label}.`)}>Start</Button>}
            {isManualExercise(id) && <Button size="compact" disabled={busy}
              onClick={() => mutate(signal => service.done(id, signal), () => setNotice("Exercise recorded."))}>I did it</Button>}
          </div>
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
          onThread={() => {
            if (selected.value?.record.thread_id) {
              useCoachDockStore.getState().openCoachThread(selected.value.record.thread_id);
              openChatDock();
            } else {
              go("conversations");
              setAboutRecord(selected.value?.record.id ?? null);
            }
          }}
          onStart={status?.available && !selected.value.record.thread_id
            ? () => startCoaching("Help me think through this journal entry.", selected.value) : undefined} />}
      </LoadState>}

      {recoveryItem && <section className="coach-detail" aria-label="Restore imported Goal">
        <h3>Restore imported Goal</h3>
        <p>Use Operator ownership and recovery to create fresh work for this Goal. Then enter the recovery journal ID.</p>
        <form className="coach-form" onSubmit={(event) => {
          event.preventDefault();
          if (recoveryId.trim()) restore(recoveryItem, recoveryId.trim());
        }}>
          <Field label="Recovery journal ID"><Input maxLength={128} value={recoveryId} onChange={(event) => setRecoveryId(event.target.value)} /></Field>
          <div className="coach-row">
            <Button type="submit" variant="primary" disabled={busy || !recoveryId.trim()}>Restore Goal</Button>
            <Button onClick={() => { setRecoveryItem(null); setRecoveryId(""); }}>Cancel</Button>
          </div>
        </form>
      </section>}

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
