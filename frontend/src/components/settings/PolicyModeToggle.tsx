import { useState, useEffect } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";

export interface PolicyModeOption<T extends string> {
  value: T;
  label: string;
  desc: string;
}

export interface PolicyModeToggleProps<T extends string> {
  /** Settings endpoint under the API root, e.g. "/api/settings/approval-mode". */
  endpoint: string;
  modes: PolicyModeOption<T>[];
  /** Value shown before the endpoint read resolves. */
  defaultMode: T;
  title: string;
  /** Runs after a successful save; awaited with the save so a failure is ignored like the PUT's. */
  onSaved?: (mode: T) => void | Promise<void>;
}

/**
 * One parameterized policy-mode toggle: reads the current mode on mount, PUTs the
 * chosen mode, and shows the backend's strictness reason. Shared by the approval,
 * tool-policy, MCP-policy and interruption toggles; each wrapper keeps its own
 * modes list, endpoint, default and save hook.
 */
export function PolicyModeToggle<T extends string>({
  endpoint,
  modes,
  defaultMode,
  title,
  onSaved,
}: PolicyModeToggleProps<T>) {
  const [mode, setMode] = useState<T>(defaultMode);
  const [reason, setReason] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    apiFetch(`${API_URL}${endpoint}`)
      .then((r) => r.ok ? r.json() : null)
      .then((data) => {
        if (data?.mode) setMode(data.mode);
        setReason(data?.reason ?? null);
      })
      .catch(() => {});
  }, [endpoint]);

  const handleSelect = async (m: T) => {
    if (m === mode || loading) return;
    setLoading(true);
    try {
      const res = await apiFetch(`${API_URL}${endpoint}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: m }),
      });
      if (res.ok) {
        setMode(m);
        setReason(null);
        await onSaved?.(m);
      }
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="px-1">
      <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-2">
        {title}
      </div>
      <div className="flex gap-1">
        {modes.map((m) => {
          const selected = mode === m.value;
          return (
            <button
              key={m.value}
              onClick={() => handleSelect(m.value)}
              disabled={loading}
              className={`flex-1 px-1 py-1 border rounded-sm text-center transition-colors ${
                selected
                  ? "text-retro-highlight border-retro-highlight"
                  : "text-retro-text/40 border-retro-text/20 hover:text-retro-text/60 hover:border-retro-text/40"
              }`}
            >
              <div className="text-[10px] font-bold uppercase tracking-wider">{m.label}</div>
              <div className="text-[9px] mt-0.5 opacity-70">{m.desc}</div>
            </button>
          );
        })}
      </div>
      {reason && <p role="status" className="text-[10px] mt-1 text-retro-text">{reason}</p>}
    </div>
  );
}