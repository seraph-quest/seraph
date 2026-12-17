import { useEffect, useState } from "react";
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

export function MemorySettingsPanel() {
  const [records, setRecords] = useState<MemoryRecordPreview[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    void apiFetch(`${API_URL}/api/memory/records?limit=5`, { signal: controller.signal })
      .then(async (response) => {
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
        if ((error as { name?: string })?.name !== "AbortError") {
          setUnavailable(true);
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoaded(true);
        }
      });
    return () => controller.abort();
  }, []);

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

  return (
    <div data-testid="memory-settings-panel">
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
    </div>
  );
}
