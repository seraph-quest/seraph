import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { Button, EmptyState, LoadState, Pill } from "../ui";
import {
  CONNECTION_SOURCES,
  CONNECTION_STATUS_TONE,
  CONNECTION_STATUS_WORDS,
  checkingRow,
  connectionActionLabel,
  desktopRow,
  readConnectionSource,
  sortConnectionRows,
  unavailableRow,
  type ConnectionRow,
  type ConnectionSource,
  type DesktopConnectionInput,
} from "../../lib/connectionsOverview";
import { openSettingsSection } from "../../lib/settingsNavigation";
import "./ConnectionsOverview.css";

export interface ConnectionsOverviewProps {
  /** The desktop app row, from the continuity read Connections already makes. Left out, there is no desktop row. */
  desktop?: DesktopConnectionInput;
  /** Called by Refresh, so the desktop row's own read runs again too. */
  onRefresh?: () => void;
  /** The sources to read; tests pass their own. */
  sources?: readonly ConnectionSource[];
  /** Hold every read (for example while the sign-in check is still running); the list reads once this turns false. */
  waiting?: boolean;
}

/** A source's last answer (null until it first answers), and whether a newer read is in flight. */
interface SourceState {
  answer: { state: "ready"; rows: ConnectionRow[] } | { state: "failed" } | null;
  busy: boolean;
}

const FIRST_READ: SourceState = { answer: null, busy: true };

/** What a row counts as for the empty state: only answered rows that show something. */
function shows(row: ConnectionRow): boolean {
  return row.status === "connected" || row.status === "needs_attention" || row.status === "unavailable";
}

/**
 * "What's connected" (#1368 slice 7): one row per connection, each with a
 * status pill, one plain line and one action that opens its card in Settings.
 * Each source fills in its own rows as soon as it answers, so a slow source
 * leaves only its own row on "Checking". Sources are read once when the list
 * mounts and again on Refresh, with no polling and no time limit; a newer read
 * aborts the older one, whose bodies stay unread and whose answers are ignored.
 * During a refresh each source keeps its last answer on screen (marked busy),
 * so rows don't collapse and a focused button is not unmounted.
 */
export function ConnectionsOverview({ desktop, onRefresh, sources = CONNECTION_SOURCES, waiting = false }: ConnectionsOverviewProps) {
  const [states, setStates] = useState<SourceState[]>(() => sources.map(() => FIRST_READ));
  const requestRef = useRef(0);
  const controllerRef = useRef<AbortController | null>(null);
  const readSourcesRef = useRef<readonly ConnectionSource[] | null>(null);
  const refreshButtonRef = useRef<HTMLButtonElement | null>(null);
  // The request id of a Try again's read, until that retry recovers or all its answers fail.
  const retryRequestRef = useRef<number | null>(null);
  const titleId = useId();

  const load = useCallback((retry = false) => {
    const request = ++requestRef.current;
    // Only a Try again's own read is tracked; any newer read supersedes a retry still in flight.
    retryRequestRef.current = retry ? request : null;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    // Each source keeps its last answer on screen until its new answer lands (new sources start fresh).
    const sameSources = readSourcesRef.current === sources;
    readSourcesRef.current = sources;
    setStates((current) => sources.map((_, index) => ({ answer: sameSources ? current[index]?.answer ?? null : null, busy: true })));
    let pending = sources.length;
    let failed = 0;
    sources.forEach((source, index) => {
      const settle = (answer: NonNullable<SourceState["answer"]>) => {
        if (request !== requestRef.current) return;
        setStates((current) => current.map((value, at) => (at === index ? { answer, busy: false } : value)));
        pending -= 1;
        if (answer.state === "failed") failed += 1;
        // A retry whose answers all failed again is over: a later recovery must not move focus.
        if (pending === 0 && failed === sources.length && retryRequestRef.current === request) retryRequestRef.current = null;
      };
      readConnectionSource(source, controller.signal).then(
        (rows) => settle({ state: "ready", rows }),
        () => settle({ state: "failed" }),
      );
    });
  }, [sources]);

  // When the sources change, load() starts their read and drops a retry still in flight.
  useEffect(() => {
    if (waiting) return;
    load();
    return () => {
      requestRef.current += 1;
      controllerRef.current?.abort();
    };
  }, [load, waiting]);

  // Refresh is never disabled: a new read supersedes whatever is still in flight.
  const refresh = (retry = false) => {
    onRefresh?.();
    // While waiting (sign-in still being checked) the accounts are not read here: they are read
    // once when waiting ends, and a read now could hit the signed-out (401) path.
    if (!waiting) load(retry);
  };

  const busyRows = new Set<string>();
  const sourceRows = sources.flatMap((source, index) => {
    const { answer, busy } = states[index] ?? FIRST_READ;
    const rows = answer === null ? [checkingRow(source)] : answer.state === "ready" ? answer.rows : [unavailableRow(source)];
    if (busy && answer !== null) rows.forEach((row) => busyRows.add(row.id));
    return rows;
  });
  const desktopLine = desktop ? desktopRow(desktop) : null;
  const allFailed = sources.length > 0 && states.length === sources.length && states.every((value) => value.answer?.state === "failed");
  const rows = sortConnectionRows(allFailed ? (desktopLine ? [desktopLine] : []) : [...sourceRows, ...(desktopLine ? [desktopLine] : [])]);
  const checking = rows.some((row) => row.status === "checking") || states.some((value) => value.answer === null);
  const reading = checking || states.some((value) => value.busy);

  // Try again lives in the all-failed alert. When answers land and the alert goes,
  // focus that fell to the page moves to Refresh rather than being lost. A layout effect,
  // so the move is part of the same commit that removes the alert: focus is never seen on
  // the page in between, by assistive technology or by a test.
  useLayoutEffect(() => {
    if (allFailed || retryRequestRef.current === null) return;
    // The alert went because the sources changed, not because the retry recovered: the read
    // effect above is about to drop that retry, and focus must not move unprompted.
    if (readSourcesRef.current !== sources) return;
    retryRequestRef.current = null;
    if (!document.activeElement || document.activeElement === document.body) refreshButtonRef.current?.focus();
  }, [allFailed, sources]);
  // Decided only from rows that have answered: never "nothing" while one is still checking.
  const empty = !allFailed && !checking && !rows.some(shows);

  return (
    <section className="cockpit-connections-overview" aria-labelledby={titleId} aria-busy={reading}>
      <div className="cockpit-connections-overview-head">
        <h2 id={titleId}>What's connected</h2>
        <Button ref={refreshButtonRef} size="compact" onClick={() => refresh()} aria-label="Refresh connections">Refresh</Button>
      </div>
      {waiting ? <LoadState state="loading" loading="Checking your connections…" /> : null}
      {!waiting && allFailed ? (
        <LoadState state="error" error="Seraph couldn't check your connections." onRetry={() => refresh(true)} />
      ) : null}
      {waiting ? null : empty ? (
        <EmptyState
          title="Nothing is connected yet"
          action={<Button variant="primary" onClick={() => openSettingsSection("accounts")}>Open Settings → Accounts</Button>}
        >
          <p>Accounts you connect in Settings show up here, with what each one can do.</p>
        </EmptyState>
      ) : rows.length > 0 ? (
        <ul className="cockpit-connections-list" aria-label="Connections">
          {rows.map((row) => (
            <li key={row.id} className="cockpit-connections-row" data-status={row.status} aria-busy={busyRows.has(row.id) || undefined}>
              <div className="cockpit-connections-row-main">
                <span className="cockpit-connections-row-name">{row.name}</span>
                {row.kind !== row.name ? <span className="cockpit-connections-row-kind">{row.kind}</span> : null}
                <span className="cockpit-connections-row-line">{row.line}</span>
              </div>
              <Pill tone={CONNECTION_STATUS_TONE[row.status]}>{CONNECTION_STATUS_WORDS[row.status]}</Pill>
              <Button size="compact" aria-label={connectionActionLabel(row)} onClick={() => openSettingsSection(row.section)}>
                Open in Settings
              </Button>
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
