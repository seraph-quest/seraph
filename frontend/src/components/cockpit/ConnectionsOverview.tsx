import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Button, EmptyState, LoadState, Pill, type LoadStatus } from "../ui";
import {
  CONNECTION_SOURCES,
  CONNECTION_STATUS_TONE,
  CONNECTION_STATUS_WORDS,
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

/**
 * "What's connected" (#1368 slice 7): one row per connection, each with a
 * status pill, one plain line and one action that opens its card in Settings.
 * It reads each source once when it mounts and again on Refresh: no polling.
 * A source that fails shows a "Couldn't check" row; the others still show.
 */
export function ConnectionsOverview({ desktop, onRefresh, sources = CONNECTION_SOURCES }: ConnectionsOverviewProps) {
  const [state, setState] = useState<LoadStatus>("loading");
  const [rows, setRows] = useState<ConnectionRow[]>([]);
  const [reading, setReading] = useState(true);
  const requestRef = useRef(0);
  const controllerRef = useRef<AbortController | null>(null);
  const titleId = useId();

  const load = useCallback(async () => {
    const request = ++requestRef.current;
    // One read at a time: a newer read aborts the older one, whose bodies stay unread.
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setReading(true);
    const settled = await Promise.allSettled(sources.map((source) => readConnectionSource(source, controller.signal)));
    if (request !== requestRef.current) return;
    const failures = settled.filter((result) => result.status === "rejected").length;
    // Nothing answered at all: one error with Try again, rather than a column of failures.
    if (sources.length > 0 && failures === sources.length) {
      setRows([]);
      setState("error");
    } else {
      setRows(settled.flatMap((result, index) => (result.status === "fulfilled" ? result.value : [unavailableRow(sources[index])])));
      setState("ready");
    }
    setReading(false);
  }, [sources]);

  useEffect(() => {
    void load();
    return () => {
      requestRef.current += 1;
      controllerRef.current?.abort();
    };
  }, [load]);

  const refresh = () => {
    onRefresh?.();
    void load();
  };

  const all = sortConnectionRows(desktop ? [...rows, desktopRow(desktop)] : rows);
  const anything = all.some((row) => row.status !== "not_connected");
  const shown: LoadStatus = state === "ready" && !anything ? "empty" : state;

  return (
    <section className="cockpit-connections-overview" aria-labelledby={titleId} aria-busy={reading}>
      <div className="cockpit-connections-overview-head">
        <h2 id={titleId}>What's connected</h2>
        <Button size="compact" onClick={refresh} disabled={reading} aria-label="Refresh connections">
          {reading ? "Checking…" : "Refresh"}
        </Button>
      </div>
      <LoadState
        state={shown}
        loading="Checking your connections…"
        error="Seraph couldn't check your connections."
        onRetry={refresh}
        retryDisabled={reading}
        empty={(
          <EmptyState
            title="Nothing is connected yet"
            action={<Button variant="primary" onClick={() => openSettingsSection("accounts")}>Open Settings → Accounts</Button>}
          >
            <p>Accounts you connect in Settings show up here, with what each one can do.</p>
          </EmptyState>
        )}
      >
        <ul className="cockpit-connections-list" aria-label="Connections">
          {all.map((row) => (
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
      </LoadState>
    </section>
  );
}
