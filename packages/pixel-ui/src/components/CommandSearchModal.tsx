import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import {
  BadgeTone,
  ButtonVariant,
  CatalogSearchKind,
  FrameVariant,
  PixelIconName,
  type CatalogSearchEntry,
  type CatalogSearchResponse,
} from "../types";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface CommandSearchModalProps {
  bridge: SeraphHostBridge;
  open: boolean;
  onClose: () => void;
  onSelectEntry: (entry: CatalogSearchEntry) => void;
}

enum SearchFilterTab {
  All = "all",
  Connection = CatalogSearchKind.Connection,
  Skill = CatalogSearchKind.Skill,
  Pack = CatalogSearchKind.Pack,
  Routine = CatalogSearchKind.Routine,
  Tool = CatalogSearchKind.Tool,
  Setting = CatalogSearchKind.Setting,
}

const KIND_FILTERS: ReadonlyArray<{ id: SearchFilterTab; label: string }> = [
  { id: SearchFilterTab.All, label: "All" },
  { id: SearchFilterTab.Connection, label: "Connections" },
  { id: SearchFilterTab.Skill, label: "Skills" },
  { id: SearchFilterTab.Pack, label: "Packs" },
  { id: SearchFilterTab.Routine, label: "Routines" },
  { id: SearchFilterTab.Tool, label: "Tools" },
  { id: SearchFilterTab.Setting, label: "Settings" },
];

const EMPTY_QUERY_KIND_PRIORITY: Readonly<Record<string, number>> = {
  [CatalogSearchKind.Connection]: 0,
  [CatalogSearchKind.Setting]: 1,
  [CatalogSearchKind.Routine]: 2,
  [CatalogSearchKind.Blueprint]: 2,
  [CatalogSearchKind.Pack]: 3,
  [CatalogSearchKind.Skill]: 4,
  [CatalogSearchKind.Tool]: 5,
};

const LIVE_STATUSES: ReadonlySet<string> = new Set([
  "connected",
  "ready",
  "active",
  "enabled",
]);

const WARNING_STATUSES: ReadonlySet<string> = new Set([
  "degraded",
  "partial",
  "pending",
  "requires_config",
  "needs_setup",
]);

const ERROR_STATUSES: ReadonlySet<string> = new Set([
  "error",
  "blocked",
  "failed",
  "offline",
  "revoked",
]);

export function statusBadgeTone(status: string): BadgeTone {
  const normalized = status.trim().toLowerCase();
  if (LIVE_STATUSES.has(normalized)) {
    return BadgeTone.Ready;
  }
  if (WARNING_STATUSES.has(normalized)) {
    return BadgeTone.NeedsYou;
  }
  if (ERROR_STATUSES.has(normalized)) {
    return BadgeTone.Blocked;
  }
  return BadgeTone.Off;
}

function matchesKindTab(entry: CatalogSearchEntry, tab: SearchFilterTab): boolean {
  if (tab === SearchFilterTab.All) return true;
  if (tab === SearchFilterTab.Routine) {
    return entry.kind === CatalogSearchKind.Routine || entry.kind === CatalogSearchKind.Blueprint;
  }
  return entry.kind === tab;
}

function scoreEntry(entry: CatalogSearchEntry, queryLower: string, tokens: readonly string[]): number {
  if (!queryLower) {
    return 1;
  }
  const titleL = entry.title.toLowerCase();
  const idL = entry.id.toLowerCase();
  const subL = (entry.subtitle ?? "").toLowerCase();
  const descL = (entry.description ?? "").toLowerCase();
  const tagsL = (entry.tags ?? []).join(" ").toLowerCase();
  const haystack = `${idL} ${titleL} ${subL} ${descL} ${tagsL}`;

  for (const tok of tokens) {
    if (!haystack.includes(tok)) {
      return 0;
    }
  }

  let score = 10;
  if (idL === queryLower || titleL === queryLower) {
    score += 100;
  } else if (titleL.startsWith(queryLower) || idL.startsWith(queryLower)) {
    score += 60;
  } else if (titleL.includes(queryLower) || idL.includes(queryLower)) {
    score += 40;
  } else if (tagsL.includes(queryLower)) {
    score += 25;
  } else if (descL.includes(queryLower) || subL.includes(queryLower)) {
    score += 15;
  }
  return score;
}

function kindPriority(kind: string): number {
  return EMPTY_QUERY_KIND_PRIORITY[kind] ?? 6;
}

export function CommandSearchModal({
  bridge,
  open,
  onClose,
  onSelectEntry,
}: CommandSearchModalProps) {
  const [query, setQuery] = useState("");
  const [kindFilter, setKindFilter] = useState<SearchFilterTab>(SearchFilterTab.All);
  const [allEntries, setAllEntries] = useState<CatalogSearchEntry[]>([]);
  const [totalCount, setTotalCount] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const reqSeqRef = useRef(0);

  useEffect(() => {
    setAllEntries([]);
    setTotalCount(null);
  }, [bridge]);

  useEffect(() => {
    if (!open) {
      reqSeqRef.current += 1;
      return;
    }
    const frame = typeof requestAnimationFrame === "function"
      ? requestAnimationFrame(() => inputRef.current?.focus())
      : null;

    const seq = ++reqSeqRef.current;
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    setLoading(true);
    setError(null);

    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/catalog/search?limit=500", {
          cache: "no-store",
          signal: controller?.signal,
        });
        if (seq !== reqSeqRef.current) return;
        if (!resp.ok) {
          setError(`Search unavailable (HTTP ${resp.status})`);
          setAllEntries([]);
          setTotalCount(null);
          return;
        }
        const payload = (await resp.json()) as CatalogSearchResponse;
        if (seq !== reqSeqRef.current) return;
        const fetchedItems = Array.isArray(payload.items) ? payload.items : [];
        setAllEntries(fetchedItems);
        setTotalCount(typeof payload.total === "number" ? payload.total : fetchedItems.length);
        setActiveIndex(0);
      } catch (err) {
        if (seq !== reqSeqRef.current) return;
        if (controller?.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) {
          return;
        }
        setError("Could not reach Seraph search index.");
        setAllEntries([]);
        setTotalCount(null);
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
        }
      }
    })();

    return () => {
      reqSeqRef.current += 1;
      controller?.abort();
      if (frame !== null && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(frame);
      }
    };
  }, [open, bridge]);

  const items = useMemo(() => {
    const cleanQuery = query.trim().toLowerCase();
    const tokens = cleanQuery ? cleanQuery.split(/\s+/).filter(Boolean) : [];
    const scored: Array<{ score: number; prio: number; titleL: string; entry: CatalogSearchEntry }> = [];

    for (const entry of allEntries) {
      if (!matchesKindTab(entry, kindFilter)) continue;
      const score = scoreEntry(entry, cleanQuery, tokens);
      if (score <= 0) continue;
      scored.push({
        score,
        prio: kindPriority(entry.kind),
        titleL: entry.title.toLowerCase(),
        entry,
      });
    }

    scored.sort((a, b) => {
      if (cleanQuery) {
        if (b.score !== a.score) return b.score - a.score;
        if (a.prio !== b.prio) return a.prio - b.prio;
      } else {
        if (a.prio !== b.prio) return a.prio - b.prio;
      }
      const titleCmp = a.titleL.localeCompare(b.titleL);
      if (titleCmp !== 0) return titleCmp;
      return a.entry.id.localeCompare(b.entry.id);
    });

    return scored.map((item) => item.entry);
  }, [allEntries, kindFilter, query]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query, kindFilter]);

  if (!open) return null;

  const safeActiveIndex = items.length === 0 ? 0 : Math.min(activeIndex, items.length - 1);

  const activate = (entry: CatalogSearchEntry) => {
    onSelectEntry(entry);
    onClose();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      onClose();
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActiveIndex((prev) => (items.length === 0 ? 0 : (prev + 1) % items.length));
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setActiveIndex((prev) => (items.length === 0 ? 0 : (prev - 1 + items.length) % items.length));
      return;
    }
    if (event.key === "Enter" && items[safeActiveIndex]) {
      event.preventDefault();
      activate(items[safeActiveIndex]);
    }
  };

  return (
    <div
      className="px-search-modal-backdrop"
      data-testid="command-search-modal"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
      onKeyDown={handleKeyDown}
    >
      <PixelFrame
        variant={FrameVariant.Gold}
        className="px-search-modal"
        role="dialog"
        aria-modal="true"
        aria-label="Universal Search"
      >
        <div className="px-search-modal-header">
          <strong className="px-title">Search Seraph</strong>
          <PixelButton
            variant={ButtonVariant.Ghost}
            compact
            aria-label="Close Search"
            onClick={onClose}
          >
            <PixelIcon name={PixelIconName.Close} />
            <span>Esc</span>
          </PixelButton>
        </div>

        <div className="px-search-modal-controls">
          <input
            ref={inputRef}
            className="px-input"
            type="search"
            aria-label="Search connections, skills, packs, routines, tools, and settings"
            placeholder="Search connections, skills, packs, routines, tools, settings…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />

          <div className="px-search-modal-tabs" role="tablist" aria-label="Search kind filter">
            {KIND_FILTERS.map((filter) => (
              <PixelButton
                key={filter.id}
                variant={kindFilter === filter.id ? ButtonVariant.Primary : ButtonVariant.Ghost}
                compact
                aria-pressed={kindFilter === filter.id}
                onClick={() => setKindFilter(filter.id)}
              >
                <span>{filter.label}</span>
              </PixelButton>
            ))}
          </div>
        </div>

        <div className="px-search-modal-body">
          {error ? (
            <div className="px-muted" role="alert">{error}</div>
          ) : loading && allEntries.length === 0 ? (
            <div className="px-muted">Searching…</div>
          ) : items.length === 0 ? (
            <div className="px-muted">No matching connections, skills, packs, routines, tools, or settings.</div>
          ) : (
            <ul className="px-list" role="listbox" aria-label="Search results" data-testid="command-search-results">
              {items.map((entry, idx) => (
                <li
                  key={entry.id}
                  role="option"
                  aria-selected={idx === safeActiveIndex}
                  className="px-search-result-item"
                  data-testid={`search-result-${entry.id}`}
                >
                  <button
                    type="button"
                    className={
                      idx === safeActiveIndex
                        ? "px-search-result-btn px-search-result-btn--active"
                        : "px-search-result-btn"
                    }
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={() => activate(entry)}
                  >
                    <div className="px-row-between" style={{ width: "100%" }}>
                      <strong className="px-search-result-title">{entry.title}</strong>
                      <div className="px-row-gap">
                        {entry.status ? (
                          <PixelBadge tone={statusBadgeTone(entry.status)}>
                            {entry.status}
                          </PixelBadge>
                        ) : null}
                        <PixelBadge tone={BadgeTone.Off}>{entry.kind}</PixelBadge>
                      </div>
                    </div>
                    {entry.subtitle ? (
                      <div className="px-search-result-subtitle">{entry.subtitle}</div>
                    ) : null}
                    {entry.description ? (
                      <div className="px-muted">{entry.description}</div>
                    ) : null}
                  </button>
                </li>
              ))}
            </ul>
          )}
          {totalCount !== null && totalCount > allEntries.length ? (
            <div className="px-muted" data-testid="command-search-truncated">
              Showing {allEntries.length} of {totalCount} indexed items.
            </div>
          ) : null}
        </div>
      </PixelFrame>
    </div>
  );
}
