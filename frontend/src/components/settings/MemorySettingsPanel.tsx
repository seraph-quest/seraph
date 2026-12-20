import { useCallback, useEffect, useRef, useState } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { useChatStore } from "../../stores/chatStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import { SettingsRow, settingsActionClass } from "./settingsLayout";

interface MemoryRecordPreview {
  id: string;
  kind?: string;
  summary?: string;
  content?: string;
}

interface DreamingSuggestionItem {
  title?: string;
  name?: string;
  label?: string;
  summary?: string;
  description?: string;
  reason?: string;
}

interface DreamingStatusPayload {
  summary?: string | null;
  last_summary?: string | null;
  last_run_at?: string | null;
  timestamp?: string | null;
  last_synthesis_at?: string | null;
  ran_at?: string | null;
  created?: number;
  merged?: number;
  created_count?: number;
  merged_count?: number;
  counts?: {
    created?: number;
    merged?: number;
  };
  capability_suggestions?: Array<string | DreamingSuggestionItem>;
  last_run?: {
    summary?: string | null;
    timestamp?: string | null;
    ran_at?: string | null;
    created_at?: string | null;
    created?: number;
    merged?: number;
    created_count?: number;
    merged_count?: number;
    capability_suggestions?: Array<string | DreamingSuggestionItem>;
  } | null;
}

interface DreamingStatusView {
  summary: string | null;
  timestamp: string | null;
  createdCount: number;
  mergedCount: number;
  capabilitySuggestions: string[];
}

function formatSuggestion(item: string | DreamingSuggestionItem): string | null {
  if (typeof item === "string") {
    const trimmed = item.trim();
    return trimmed || null;
  }
  if (!item || typeof item !== "object") return null;
  const heading = (item.title || item.name || item.label || "").trim();
  const detail = (item.summary || item.description || item.reason || "").trim();
  if (heading && detail && heading !== detail) return `${heading}: ${detail}`;
  return heading || detail || null;
}

function normalizeDreamingStatus(payload: DreamingStatusPayload | null): DreamingStatusView {
  const run = payload?.last_run ?? null;
  const rawSummary = payload?.summary ?? payload?.last_summary ?? run?.summary ?? null;
  const summary = typeof rawSummary === "string" && rawSummary.trim() ? rawSummary.trim() : null;
  const rawTimestamp =
    payload?.last_run_at
    ?? payload?.timestamp
    ?? payload?.last_synthesis_at
    ?? payload?.ran_at
    ?? run?.ran_at
    ?? run?.timestamp
    ?? run?.created_at
    ?? null;
  const timestamp = typeof rawTimestamp === "string" && rawTimestamp.trim() ? rawTimestamp.trim() : null;
  const createdCount = Number(
    payload?.created_count ?? payload?.created ?? payload?.counts?.created ?? run?.created_count ?? run?.created ?? 0,
  );
  const mergedCount = Number(
    payload?.merged_count ?? payload?.merged ?? payload?.counts?.merged ?? run?.merged_count ?? run?.merged ?? 0,
  );
  const rawSuggestions = payload?.capability_suggestions ?? run?.capability_suggestions ?? [];
  const capabilitySuggestions = Array.isArray(rawSuggestions)
    ? rawSuggestions.map(formatSuggestion).filter((value): value is string => value !== null)
    : [];
  return {
    summary,
    timestamp,
    createdCount: Number.isFinite(createdCount) ? createdCount : 0,
    mergedCount: Number.isFinite(mergedCount) ? mergedCount : 0,
    capabilitySuggestions,
  };
}

function formatDreamingTimestamp(value: string): string {
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return value;
  return new Date(parsed).toLocaleString();
}

export function MemorySettingsPanel() {
  const [records, setRecords] = useState<MemoryRecordPreview[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [unavailable, setUnavailable] = useState(false);

  const [dreaming, setDreaming] = useState<DreamingStatusView | null>(null);
  const [dreamingLoaded, setDreamingLoaded] = useState(false);
  const [dreamingUnavailable, setDreamingUnavailable] = useState(false);
  const [runningSynthesis, setRunningSynthesis] = useState(false);
  const [dreamingError, setDreamingError] = useState<string | null>(null);
  const [dreamingNotice, setDreamingNotice] = useState<string | null>(null);

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const refreshAll = useCallback(async (signal?: AbortSignal) => {
    const recordsRequest = apiFetch(`${API_URL}/api/memory/records?limit=5`, { signal })
      .then(async (response) => {
        if (!mountedRef.current || signal?.aborted) return;
        if (!response.ok) {
          setUnavailable(true);
          return;
        }
        const payload = (await response.json()) as { items?: MemoryRecordPreview[]; records?: MemoryRecordPreview[] };
        const list = Array.isArray(payload.items)
          ? payload.items
          : Array.isArray(payload.records)
            ? payload.records
            : [];
        setRecords(list.slice(0, 5));
        setUnavailable(false);
      })
      .catch((error: unknown) => {
        if (!mountedRef.current || signal?.aborted) return;
        if ((error as { name?: string })?.name !== "AbortError") {
          setUnavailable(true);
        }
      })
      .finally(() => {
        if (mountedRef.current && !signal?.aborted) {
          setLoaded(true);
        }
      });

    const dreamingRequest = apiFetch(`${API_URL}/api/memory/dreaming/status`, { signal })
      .then(async (response) => {
        if (!mountedRef.current || signal?.aborted) return;
        if (!response.ok) {
          setDreamingUnavailable(true);
          return;
        }
        const payload = (await response.json().catch(() => null)) as DreamingStatusPayload | null;
        setDreaming(normalizeDreamingStatus(payload));
        setDreamingUnavailable(false);
      })
      .catch((error: unknown) => {
        if (!mountedRef.current || signal?.aborted) return;
        if ((error as { name?: string })?.name !== "AbortError") {
          setDreamingUnavailable(true);
        }
      })
      .finally(() => {
        if (mountedRef.current && !signal?.aborted) {
          setDreamingLoaded(true);
        }
      });

    await Promise.all([recordsRequest, dreamingRequest]);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void refreshAll(controller.signal);
    return () => controller.abort();
  }, [refreshAll]);

  const handleRunSynthesis = async () => {
    if (runningSynthesis) return;
    setRunningSynthesis(true);
    setDreamingError(null);
    setDreamingNotice(null);
    try {
      const response = await apiFetch(`${API_URL}/api/memory/dreaming/run`, {
        method: "POST",
      });
      const payload = (await response.json().catch(() => null)) as
        | { outcome?: string; reason?: string; detail?: { reason?: string; code?: string } }
        | null;
      if (!mountedRef.current) return;
      if (!response.ok) {
        const detail = payload?.detail?.reason ?? payload?.detail?.code;
        setDreamingError(
          detail
            ? `Dreaming synthesis blocked (${detail}).`
            : "Dreaming synthesis failed. Try again when the backend is ready.",
        );
        return;
      }
      const outcome = payload?.outcome;
      if (outcome === "failed" || outcome === "timed_out") {
        setDreamingError(
          outcome === "timed_out"
            ? "Dreaming synthesis timed out. Try again when the model server is idle."
            : "Dreaming synthesis failed. Try again when the backend is ready.",
        );
        await refreshAll();
        return;
      }
      if (outcome === "skipped") {
        setDreamingNotice(
          payload?.reason === "insufficient_signals"
            ? "Dreaming synthesis skipped: not enough new cross-source signals yet."
            : "Dreaming synthesis skipped.",
        );
        return;
      }
      setDreamingNotice(
        outcome === "partially_succeeded"
          ? "Dreaming synthesis partially completed."
          : "Dreaming synthesis complete.",
      );
      await refreshAll();
    } catch {
      if (mountedRef.current) {
        setDreamingError("Dreaming synthesis failed. Try again when the backend is ready.");
      }
    } finally {
      if (mountedRef.current) {
        setRunningSynthesis(false);
      }
    }
  };

  const openLibrary = () => {
    useCockpitLayoutStore.getState().setActiveSection("library");
    useChatStore.getState().setSettingsPanelOpen(false);
  };

  const statusText = !loaded
    ? "Loading memory summary…"
    : unavailable
      ? "Keyword and sourced-fact memory run automatically without an embedding model."
      : records.length > 0
        ? `Showing ${records.length} recent saved memory item${records.length === 1 ? "" : "s"}. Keyword search (FTS5) works automatically without embeddings.`
        : "No memories saved yet. Keyword search (FTS5) works automatically once Seraph extracts memories from conversations.";

  const hasDreamingRun = Boolean(dreaming && (dreaming.summary || dreaming.timestamp || dreaming.createdCount > 0 || dreaming.mergedCount > 0));
  const dreamingStatusText = !dreamingLoaded
    ? "Loading Dreaming synthesis status…"
    : dreamingUnavailable
      ? "Dreaming synthesis status is unavailable right now."
      : hasDreamingRun && dreaming
        ? `Last synthesis: Created ${dreaming.createdCount} · Merged ${dreaming.mergedCount}${dreaming.timestamp ? ` (${formatDreamingTimestamp(dreaming.timestamp)})` : ""}`
        : "No Dreaming synthesis run recorded yet.";

  return (
    <div data-testid="memory-settings-panel" className="flex flex-col gap-3">
      <SettingsRow
        label="Memory"
        tone={unavailable ? "off" : "good"}
        status={statusText}
        detail="Vector search in Settings → Model is optional and only needed if you configure a dedicated embedding model."
        action={
          <button type="button" className={settingsActionClass} onClick={openLibrary}>
            Open Library
          </button>
        }
      >
        {records.length > 0 && (
          <ul className="mt-2 space-y-1 text-xs text-retro-text/80">
            {records.map((record) => {
              const text = (record.summary || record.content || "").trim();
              if (!text) return null;
              return (
                <li key={record.id} className="truncate">
                  {record.kind ? <span className="font-mono text-retro-highlight">[{record.kind}] </span> : null}
                  <span>{text}</span>
                </li>
              );
            })}
          </ul>
        )}
      </SettingsRow>

      <SettingsRow
        label="Dreaming"
        tone={dreamingUnavailable ? "off" : "good"}
        status={dreamingStatusText}
        statusTestId="dreaming-status-text"
        detail="Memory Dreaming consolidates recent notes and surfaces capability suggestions for operator review."
        action={
          <button
            type="button"
            className={settingsActionClass}
            disabled={runningSynthesis}
            onClick={() => void handleRunSynthesis()}
          >
            {runningSynthesis ? "Running synthesis…" : "Run synthesis now"}
          </button>
        }
      >
        {dreaming?.summary && (
          <p className="mt-2 text-xs text-retro-text/90" data-testid="dreaming-summary">
            {dreaming.summary}
          </p>
        )}
        {dreaming && dreaming.capabilitySuggestions.length > 0 && (
          <div className="mt-2 space-y-1" data-testid="dreaming-capability-suggestions">
            <div className="ui-label">Capability suggestions (for review)</div>
            <ul className="space-y-1 text-xs text-retro-text/80">
              {dreaming.capabilitySuggestions.map((suggestion, index) => (
                <li key={`${index}:${suggestion}`}>{suggestion}</li>
              ))}
            </ul>
          </div>
        )}
        {dreamingNotice && (
          <p role="status" className="mt-2 text-xs text-retro-highlight">
            {dreamingNotice}
          </p>
        )}
        {dreamingError && (
          <p role="alert" className="mt-2 text-xs text-red-400">
            {dreamingError}
          </p>
        )}
      </SettingsRow>
    </div>
  );
}
