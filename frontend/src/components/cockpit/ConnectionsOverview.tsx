import { useCallback, useEffect, useId, useRef, useState } from "react";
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
}

/** One source's answer: still checking, its rows, or a failed read. */
type SourceAnswer = { state: "checking" } | { state: "ready"; rows: ConnectionRow[] } | { state: "failed" };

const CHECKING: SourceAnswer = { state: "checking" };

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
 */
export function ConnectionsOverview({ desktop, onRefresh, sources = CONNECTION_SOURCES }: ConnectionsOverviewProps) {
  const [answers, setAnswers] = useState<SourceAnswer[]>(() => sources.map(() => CHECKING));
  const requestRef = useRef(0);
  const controllerRef = useRef<AbortController | null>(null);
  const titleId = useId();

  const load = useCallback(() => {
    const request = ++requestRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setAnswers(sources.map(() => CHECKING));
    sources.forEach((source, index) => {
      const settle = (answer: SourceAnswer) => {
        if (request !== requestRef.current) return;
        setAnswers((current) => current.map((value, at) => (at === index ? answer : value)));
      };
      readConnectionSource(source, controller.signal).then(
        (rows) => settle({ state: "ready", rows }),
        () => settle({ state: "failed" }),
      );
    });
  }, [sources]);

  useEffect(() => {
    load();
    return () => {
      requestRef.current += 1;
      controllerRef.current?.abort();
    };
  }, [load]);

  // Refresh is never disabled: a new read supersedes whatever is still in flight.
  const refresh = () => {
    onRefresh?.();
    load();
  };

  const sourceRows = sources.flatMap((source, index) => {
    const answer = answers[index] ?? CHECKING;
    if (answer.state === "ready") return answer.rows;
    return [answer.state === "failed" ? unavailableRow(source) : checkingRow(source)];
  });
  const desktopLine = desktop ? desktopRow(desktop) : null;
  const allFailed = sources.length > 0 && answers.length === sources.length && answers.every((answer) => answer.state === "failed");
  const rows = sortConnectionRows(allFailed ? (desktopLine ? [desktopLine] : []) : [...sourceRows, ...(desktopLine ? [desktopLine] : [])]);
  const checking = rows.some((row) => row.status === "checking") || answers.some((answer) => answer.state === "checking");
  // Decided only from rows that have answered: never "nothing" while one is still checking.
  const empty = !allFailed && !checking && !rows.some(shows);

  return (
    <section className="cockpit-connections-overview" aria-labelledby={titleId} aria-busy={checking}>
      <div className="cockpit-connections-overview-head">
        <h2 id={titleId}>What's connected</h2>
        <Button size="compact" onClick={refresh} aria-label="Refresh connections">Refresh</Button>
      </div>
      {allFailed ? (
        <LoadState state="error" error="Seraph couldn't check your connections." onRetry={refresh} />
      ) : null}
      {empty ? (
        <EmptyState
          title="Nothing is connected yet"
          action={<Button variant="primary" onClick={() => openSettingsSection("accounts")}>Open Settings → Accounts</Button>}
        >
          <p>Accounts you connect in Settings show up here, with what each one can do.</p>
        </EmptyState>
      ) : rows.length > 0 ? (
        <ul className="cockpit-connections-list" aria-label="Connections">
          {rows.map((row) => (
            <li key={row.id} className="cockpit-connections-row" data-status={row.status}>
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
