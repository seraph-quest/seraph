import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type CoachJournalItem,
  type CoachMorningFocus,
  type CoachRhythmSnapshot,
} from "../types";
import { type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon, PixelTabs } from "./primitives";

export interface CoachConsoleModalProps {
  bridge: SeraphHostBridge;
  open: boolean;
  onClose: () => void;
}

enum CoachConsoleTab {
  Journal = "journal",
  Rhythm = "rhythm",
  CheckIns = "checkins",
  Turns = "turns",
}

const COACH_TABS = [
  { id: CoachConsoleTab.Journal, label: "Journal", icon: <PixelIcon name={PixelIconName.Codex} /> },
  { id: CoachConsoleTab.Rhythm, label: "Rhythm", icon: <PixelIcon name={PixelIconName.Spark} /> },
  { id: CoachConsoleTab.CheckIns, label: "Check-ins", icon: <PixelIcon name={PixelIconName.Check} /> },
  { id: CoachConsoleTab.Turns, label: "Coach Turn", icon: <PixelIcon name={PixelIconName.Send} /> },
];

export function CoachConsoleModal({ bridge, open, onClose }: CoachConsoleModalProps) {
  const [activeTab, setActiveTab] = useState<CoachConsoleTab>(CoachConsoleTab.Journal);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [journal, setJournal] = useState<CoachJournalItem[]>([]);
  const [rhythm, setRhythm] = useState<CoachRhythmSnapshot | null>(null);
  const [morningFocus, setMorningFocus] = useState<CoachMorningFocus | null>(null);
  const [coachStatus, setCoachStatus] = useState<string | null>(null);
  const [turnDraft, setTurnDraft] = useState("");
  const [turnReply, setTurnReply] = useState<string | null>(null);
  const [turnBusy, setTurnBusy] = useState(false);

  const loadCoach = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [journalRes, rhythmRes, focusRes, statusRes] = await Promise.allSettled([
        bridge.apiFetch("/api/coach/journal/records", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/rhythm", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/checkins/morning/focus", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/conversation/status", { cache: "no-store" }),
      ]);
      if (journalRes.status === "fulfilled" && journalRes.value.ok) {
        const data: unknown = await journalRes.value.json().catch(() => null);
        setJournal(Array.isArray(data) ? (data as CoachJournalItem[]) : []);
      }
      if (rhythmRes.status === "fulfilled" && rhythmRes.value.ok) {
        const data = (await rhythmRes.value.json().catch(() => null)) as CoachRhythmSnapshot | null;
        setRhythm(data);
      }
      if (focusRes.status === "fulfilled" && focusRes.value.ok) {
        const data = (await focusRes.value.json().catch(() => null)) as CoachMorningFocus | null;
        setMorningFocus(data);
      }
      if (statusRes.status === "fulfilled" && statusRes.value.ok) {
        const data = (await statusRes.value.json().catch(() => null)) as { status?: string; state?: string } | null;
        setCoachStatus(data?.status ?? data?.state ?? "active");
      }
      if ([journalRes, rhythmRes, focusRes, statusRes].every((r) => r.status === "rejected" || !r.value.ok)) {
        setError("Coach service is unavailable.");
      }
    } catch {
      setError("Could not load Coach data.");
    } finally {
      setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    if (!open) return;
    void loadCoach();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, loadCoach, onClose]);

  if (!open) return null;

  const handleSendTurn = async (event: FormEvent) => {
    event.preventDefault();
    const message = turnDraft.trim();
    if (!message || turnBusy) return;
    setTurnBusy(true);
    setError(null);
    setTurnReply(null);
    try {
      const resp = await bridge.apiFetch("/api/coach/conversation/turns", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message }),
      });
      if (!resp.ok) {
        setError(`Coach turn failed (HTTP ${resp.status}).`);
        return;
      }
      const payload = (await resp.json().catch(() => null)) as {
        reply?: string;
        content?: string;
        message?: string;
      } | null;
      setTurnDraft("");
      setTurnReply(payload?.reply ?? payload?.content ?? payload?.message ?? "Turn recorded.");
      await loadCoach();
    } catch {
      setError("Coach turn failed due to a network error.");
    } finally {
      setTurnBusy(false);
    }
  };

  return (
    <div
      className="px-drawer-backdrop"
      data-testid="coach-console-backdrop"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <PixelFrame
        variant={FrameVariant.Gold}
        className="px-drawer-panel"
        role="dialog"
        aria-modal="true"
        aria-label="Coach Console"
        data-testid="coach-console-modal"
      >
        <div className="px-drawer-header">
          <div className="px-row-between">
            <div className="px-row-gap">
              <h2 className="px-title">Coach Console</h2>
              {coachStatus ? <PixelBadge tone={BadgeTone.Ready}>{coachStatus}</PixelBadge> : null}
            </div>
            <div className="px-row-gap">
              <PixelButton variant={ButtonVariant.Ghost} disabled={loading} onClick={() => void loadCoach()}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
              <PixelButton variant={ButtonVariant.Secondary} onClick={onClose}>
                <PixelIcon name={PixelIconName.Close} />
                <span>Close</span>
              </PixelButton>
            </div>
          </div>
          <PixelTabs
            tabs={COACH_TABS}
            active={activeTab}
            onSelect={setActiveTab}
            ariaLabel="Coach Sections"
          />
        </div>

        <div className="px-drawer-body">
          {error ? (
            <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
              <div className="px-muted" role="alert">{error}</div>
            </PixelFrame>
          ) : null}

          {activeTab === CoachConsoleTab.Journal ? (
            <div className="px-sidebar-stack" data-testid="coach-tab-journal">
              {journal.length === 0 ? (
                <div className="px-muted">No journal records yet.</div>
              ) : (
                <ul className="px-list">
                  {journal.map((entry) => (
                    <li key={entry.record.id} className="px-list-item">
                      <div className="px-row-between">
                        <strong>{entry.record.title || entry.record.id}</strong>
                        <PixelBadge tone={BadgeTone.Working}>{entry.record.status}</PixelBadge>
                      </div>
                      <div className="px-muted">{entry.record.type}</div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ) : activeTab === CoachConsoleTab.Rhythm ? (
            <div className="px-sidebar-stack" data-testid="coach-tab-rhythm">
              <div className="px-list-item">
                <div className="px-row-between">
                  <strong>Morning check-in</strong>
                  <span>{rhythm?.morning_checkin_time || "Not scheduled"}</span>
                </div>
              </div>
              <div className="px-list-item">
                <div className="px-row-between">
                  <strong>Evening check-in</strong>
                  <span>{rhythm?.evening_checkin_time || "Not scheduled"}</span>
                </div>
              </div>
              <div className="px-list-item">
                <div className="px-row-between">
                  <strong>Cadence</strong>
                  <PixelBadge tone={rhythm?.paused ? BadgeTone.Off : BadgeTone.Ready}>
                    {rhythm?.paused ? "Paused" : "Active"}
                  </PixelBadge>
                </div>
              </div>
            </div>
          ) : activeTab === CoachConsoleTab.CheckIns ? (
            <div className="px-sidebar-stack" data-testid="coach-tab-checkins">
              {morningFocus && (morningFocus.headline || morningFocus.focus || morningFocus.summary) ? (
                <PixelFrame className="px-editor-card">
                  <strong>{morningFocus.headline || "Today's Focus"}</strong>
                  {morningFocus.focus ? <div>{morningFocus.focus}</div> : null}
                  {morningFocus.summary ? <div className="px-muted">{morningFocus.summary}</div> : null}
                </PixelFrame>
              ) : (
                <div className="px-muted">No active morning check-in focus recorded today.</div>
              )}
            </div>
          ) : (
            <div className="px-sidebar-stack" data-testid="coach-tab-turns">
              <form className="px-composer-row" onSubmit={(e) => void handleSendTurn(e)}>
                <input
                  type="text"
                  className="px-input"
                  aria-label="Coach message"
                  placeholder="Write a check-in note or reflection..."
                  value={turnDraft}
                  disabled={turnBusy}
                  onChange={(e) => setTurnDraft(e.target.value)}
                />
                <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={turnBusy || !turnDraft.trim()}>
                  <PixelIcon name={PixelIconName.Send} />
                  <span>{turnBusy ? "Sending..." : "Send"}</span>
                </PixelButton>
              </form>
              {turnReply ? (
                <PixelFrame className="px-editor-card" data-testid="coach-turn-reply">
                  <div className="px-muted">{turnReply}</div>
                </PixelFrame>
              ) : null}
            </div>
          )}
        </div>
      </PixelFrame>
    </div>
  );
}
