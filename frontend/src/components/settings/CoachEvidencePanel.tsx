import { useEffect, useRef, useState } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { SettingsGroup } from "./settingsLayout";

const SOURCES = [
  ["goals", "Goals and programme follow-through"],
  ["work", "Work board"],
  ["daily_briefing", "Daily briefing"],
  ["end_of_day_report", "End-of-day report"],
  ["calendar", "Calendar busy time"],
] as const;

type Source = typeof SOURCES[number][0];
type Preferences = Record<Source, boolean>;

function preferences(value: unknown): Preferences {
  if (typeof value !== "object" || value === null) throw new Error("Missing evidence settings");
  const parsed = {} as Preferences;
  for (const [source] of SOURCES) {
    const enabled = (value as Record<string, unknown>)[source];
    if (typeof enabled !== "boolean") throw new Error("Invalid evidence settings");
    parsed[source] = enabled;
  }
  return parsed;
}

function coachIsActive(value: unknown): boolean {
  const snapshot = value as { capability_runtime?: { seams?: unknown } } | null;
  const seams = snapshot?.capability_runtime?.seams;
  return Array.isArray(seams) && seams.some(row => row?.domain === "seraph.coach.v1" && row?.state === "active");
}

export function CoachEvidencePanel() {
  const [values, setValues] = useState<Preferences | null>(null);
  const [available, setAvailable] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [saving, setSaving] = useState(false);
  const session = useRef<AbortController | null>(null);

  useEffect(() => {
    const request = new AbortController();
    session.current = request;
    async function read() {
      const runtime = await apiFetch(`${API_URL}/api/runtime/status`, { signal: request.signal });
      if (!runtime.ok || !coachIsActive(await runtime.json()) || request.signal.aborted) return;
      setAvailable(true);
      const response = await apiFetch(`${API_URL}/api/coach/evidence/settings`, { signal: request.signal });
      if (!response.ok) throw new Error("Coach evidence preferences unavailable");
      const next = preferences(await response.json());
      if (!request.signal.aborted) {
        setValues(next);
        setError("");
      }
    }
    void read().catch(() => {
      if (!request.signal.aborted) setError("Coach work evidence settings could not be loaded.");
    });
    return () => request.abort();
  }, [reload]);

  async function change(source: Source, enabled: boolean) {
    const request = session.current;
    if (!request || saving) return;
    setSaving(true);
    setError("");
    try {
      const response = await apiFetch(`${API_URL}/api/coach/evidence/settings/${source}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
        signal: request.signal,
      });
      if (!response.ok) throw new Error("Coach evidence consent unavailable");
      const next = preferences(await response.json());
      if (!request.signal.aborted) setValues(next);
    } catch {
      if (!request.signal.aborted) {
        setValues(null);
        setError("Coach could not confirm the change. Reload these settings to check the current choice.");
      }
    } finally {
      if (!request.signal.aborted) setSaving(false);
    }
  }

  if (!available) return null;
  return (
    <SettingsGroup anchor="coach-work-evidence" title="Coach work evidence">
      <p className="cockpit-settings-note">
        Choose which work summaries Coach can read. You can turn off each source at any time.
      </p>
      {values && SOURCES.map(([source, label]) => (
        <label key={source} className="cockpit-settings-inline-row">
          <span className="cockpit-settings-label">{label}</span>
          <input type="checkbox" checked={values[source]} disabled={saving}
            onChange={(event) => void change(source, event.currentTarget.checked)} />
        </label>
      ))}
      {!values && !error && <p role="status">Loading Coach work evidence settings…</p>}
      {error && <div role="status">
        <p>{error}</p>
        <button type="button" className="cockpit-settings-choice" onClick={() => setReload(count => count + 1)}>
          Reload
        </button>
      </div>}
    </SettingsGroup>
  );
}
