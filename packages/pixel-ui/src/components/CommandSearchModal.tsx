import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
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

const KIND_FILTERS: ReadonlyArray<{ id: CatalogSearchKind | "all"; label: string }> = [
  { id: "all", label: "All" },
  { id: CatalogSearchKind.Connection, label: "Connections" },
  { id: CatalogSearchKind.Skill, label: "Skills" },
  { id: CatalogSearchKind.Pack, label: "Packs" },
  { id: CatalogSearchKind.Routine, label: "Routines" },
  { id: CatalogSearchKind.Tool, label: "Tools" },
  { id: CatalogSearchKind.Setting, label: "Settings" },
];

function kindBadgeTone(kind: string): BadgeTone {
  switch (kind) {
    case CatalogSearchKind.Connection:
      return BadgeTone.Ready;
    case CatalogSearchKind.Skill:
    case CatalogSearchKind.Pack:
      return BadgeTone.Working;
    case CatalogSearchKind.Routine:
    case CatalogSearchKind.Blueprint:
      return BadgeTone.NeedsYou;
    default:
      return BadgeTone.Off;
  }
}

export function CommandSearchModal({
  bridge,
  open,
  onClose,
  onSelectEntry,
}: CommandSearchModalProps) {
  const [query, setQuery] = useState("");
  const [kindFilter, setKindFilter] = useState<CatalogSearchKind | "all">("all");
  const [items, setItems] = useState<CatalogSearchEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const reqSeqRef = useRef(0);

  const runSearch = useCallback(
    async (q: string, kind: CatalogSearchKind | "all") => {
      const seq = ++reqSeqRef.current;
      setLoading(true);
      setError(null);
      try {
        const params = new URLSearchParams();
        if (q.trim()) params.set("q", q.trim());
        if (kind !== "all") params.set("kind", kind);
        params.set("limit", "40");
        const resp = await bridge.apiFetch(`/api/catalog/search?${params.toString()}`, {
          cache: "no-store",
        });
        if (seq !== reqSeqRef.current) return;
        if (!resp.ok) {
          setError(`Search unavailable (HTTP ${resp.status})`);
          setItems([]);
          return;
        }
        const payload = (await resp.json()) as CatalogSearchResponse;
        setItems(Array.isArray(payload.items) ? payload.items : []);
        setActiveIndex(0);
      } catch {
        if (seq !== reqSeqRef.current) return;
        setError("Could not reach Seraph search index.");
        setItems([]);
      } finally {
        if (seq === reqSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [bridge],
  );

  useEffect(() => {
    if (!open) {
      reqSeqRef.current += 1;
      return;
    }
    const frame = typeof requestAnimationFrame === "function"
      ? requestAnimationFrame(() => inputRef.current?.focus())
      : null;
    return () => {
      if (frame !== null && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(frame);
      }
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    if (!query.trim()) {
      void runSearch(query, kindFilter);
      return;
    }
    const timer = window.setTimeout(() => {
      void runSearch(query, kindFilter);
    }, 150);
    return () => window.clearTimeout(timer);
  }, [open, query, kindFilter, runSearch]);

  if (!open) return null;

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
    if (event.key === "Enter" && items[activeIndex]) {
      event.preventDefault();
      activate(items[activeIndex]);
    }
  };

  return (
    <div
      className="px-drawer-backdrop"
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
        className="px-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="Universal Search"
      >
        <div className="px-drawer-header">
          <strong>Search Seraph</strong>
          <PixelButton variant={ButtonVariant.Ghost} aria-label="Close Search" onClick={onClose}>
            <PixelIcon name={PixelIconName.Close} />
            <span>Esc</span>
          </PixelButton>
        </div>

        <div className="px-sidebar-stack">
          <input
            ref={inputRef}
            className="px-input"
            type="search"
            aria-label="Search connections, skills, packs, routines, tools, and settings"
            placeholder="Search connections, skills, packs, routines, tools, settings…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />

          <div className="px-row-gap" role="tablist" aria-label="Search kind filter">
            {KIND_FILTERS.map((filter) => (
              <PixelButton
                key={filter.id}
                variant={kindFilter === filter.id ? ButtonVariant.Primary : ButtonVariant.Ghost}
                aria-pressed={kindFilter === filter.id}
                onClick={() => setKindFilter(filter.id)}
              >
                <span>{filter.label}</span>
              </PixelButton>
            ))}
          </div>

          {error ? (
            <div className="px-muted" role="alert">{error}</div>
          ) : loading && items.length === 0 ? (
            <div className="px-muted">Searching…</div>
          ) : items.length === 0 ? (
            <div className="px-muted">No matching connections, skills, packs, routines, tools, or settings.</div>
          ) : (
            <ul className="px-list" role="listbox" aria-label="Search results" data-testid="command-search-results">
              {items.map((entry, idx) => (
                <li
                  key={entry.id}
                  role="option"
                  aria-selected={idx === activeIndex}
                  className="px-list-item"
                  data-testid={`search-result-${entry.id}`}
                >
                  <button
                    type="button"
                    className="px-btn px-btn--ghost"
                    style={{ width: "100%", textAlign: "left" }}
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={() => activate(entry)}
                  >
                    <div className="px-row-between" style={{ width: "100%" }}>
                      <strong>{entry.title}</strong>
                      <div className="px-row-gap">
                        {entry.status ? (
                          <PixelBadge tone={entry.installed ? BadgeTone.Ready : BadgeTone.Off}>
                            {entry.status}
                          </PixelBadge>
                        ) : null}
                        <PixelBadge tone={kindBadgeTone(entry.kind)}>{entry.kind}</PixelBadge>
                      </div>
                    </div>
                    {entry.description ? <div className="px-muted">{entry.description}</div> : null}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </PixelFrame>
    </div>
  );
}
