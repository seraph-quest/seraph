import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  type CoachConversationStatus,
  type CoachJournalItem,
  type CoachMorningFocus,
  type CoachRhythmSnapshot,
  type CoachThreadSummary,
  type CoachTurnInput,
  type CoachTurnResult,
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

const WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] as const;

const COACH_TABS = [
  { id: CoachConsoleTab.Journal, label: "Journal", icon: <PixelIcon name={PixelIconName.Codex} /> },
  { id: CoachConsoleTab.Rhythm, label: "Rhythm", icon: <PixelIcon name={PixelIconName.Spark} /> },
  { id: CoachConsoleTab.CheckIns, label: "Check-ins", icon: <PixelIcon name={PixelIconName.Check} /> },
  { id: CoachConsoleTab.Turns, label: "Coach Turn", icon: <PixelIcon name={PixelIconName.Send} /> },
];

function makeRefId(prefix: string): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}_${crypto.randomUUID().replace(/-/g, "")}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

function formatRhythmRule(rule: { per: string; times?: number | null }): string {
  if (rule.per === "off") return "Off";
  if (rule.per === "day") return "Daily";
  const count = typeof rule.times === "number" ? rule.times : 1;
  return `${count}x / week`;
}

export function CoachConsoleModal({ bridge, open, onClose }: CoachConsoleModalProps) {
  const [activeTab, setActiveTab] = useState<CoachConsoleTab>(CoachConsoleTab.Journal);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [journal, setJournal] = useState<CoachJournalItem[]>([]);
  const [rhythm, setRhythm] = useState<CoachRhythmSnapshot | null>(null);
  const [morningFocus, setMorningFocus] = useState<CoachMorningFocus | null>(null);
  const [coachStatus, setCoachStatus] = useState<CoachConversationStatus | null>(null);
  const [threads, setThreads] = useState<CoachThreadSummary[]>([]);
  const [activeThreadId, setActiveThreadId] = useState<string>("");
  const [expectedRevision, setExpectedRevision] = useState<number>(0);
  const [turnDraft, setTurnDraft] = useState("");
  const [turnReply, setTurnReply] = useState<string | null>(null);
  const [turnBusy, setTurnBusy] = useState(false);

  const loadThreadRevision = useCallback(
    async (threadId: string) => {
      if (!threadId) {
        setExpectedRevision(0);
        return;
      }
      try {
        const resp = await bridge.apiFetch(
          `/api/coach/journal/threads/${encodeURIComponent(threadId)}`,
          { cache: "no-store" },
        );
        if (!resp.ok) {
          setExpectedRevision(0);
          return;
        }
        const raw = resp.headers.get("X-Coach-Thread-Revision");
        const parsed = raw ? Number.parseInt(raw, 10) : Number.NaN;
        setExpectedRevision(Number.isInteger(parsed) && parsed >= 0 ? parsed : 0);
      } catch {
        setExpectedRevision(0);
      }
    },
    [bridge],
  );

  const loadCoach = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [journalRes, rhythmRes, focusRes, statusRes, threadsRes] = await Promise.allSettled([
        bridge.apiFetch("/api/coach/journal/records", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/rhythm", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/checkins/morning/focus", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/conversation/status", { cache: "no-store" }),
        bridge.apiFetch("/api/coach/journal/threads?limit=25", { cache: "no-store" }),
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
        const data = (await statusRes.value.json().catch(() => null)) as CoachConversationStatus | null;
        if (data && typeof data.available === "boolean") {
          setCoachStatus(data);
        } else {
          setCoachStatus(null);
        }
      } else {
        setCoachStatus(null);
      }
      if (threadsRes.status === "fulfilled" && threadsRes.value.ok) {
        const data: unknown = await threadsRes.value.json().catch(() => null);
        if (Array.isArray(data)) {
          setThreads(data as CoachThreadSummary[]);
        }
      }
      if (
        [journalRes, rhythmRes, focusRes, statusRes, threadsRes].every(
          (r) => r.status === "rejected" || !r.value.ok,
        )
      ) {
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

  const handleSelectThread = async (threadId: string) => {
    setActiveThreadId(threadId);
    setTurnReply(null);
    await loadThreadRevision(threadId);
  };

  const handleSendTurn = async (event: FormEvent) => {
    event.preventDefault();
    const text = turnDraft.trim();
    if (!text || turnBusy || coachStatus?.available !== true) return;
    setTurnBusy(true);
    setError(null);
    setTurnReply(null);
    const threadId = activeThreadId || makeRefId("thread");
    const payload: CoachTurnInput = {
      thread_id: threadId,
      message_id: makeRefId("msg"),
      expected_revision: activeThreadId ? expectedRevision : 0,
      text,
    };
    try {
      const resp = await bridge.apiFetch("/api/coach/conversation/turns", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        setError(`Coach turn failed (HTTP ${resp.status}).`);
        return;
      }
      const result = (await resp.json().catch(() => null)) as CoachTurnResult | null;
      setTurnDraft("");
      if (result && typeof result.thread_id === "string") {
        setActiveThreadId(result.thread_id);
        setExpectedRevision(typeof result.revision === "number" ? result.revision : 0);
        setTurnReply(typeof result.reply === "string" ? result.reply : "Turn recorded.");
      } else {
        setTurnReply("Turn recorded.");
      }
      await loadCoach();
    } catch {
      setError("Coach turn failed due to a network error.");
    } finally {
      setTurnBusy(false);
    }
  };

  const rhythmEntries = rhythm?.rules
    ? Object.entries(rhythm.rules).filter(([, rule]) => rule !== undefined)
    : [];
  const restDayLabels = Array.isArray(rhythm?.rest_days)
    ? rhythm.rest_days.map((day) => WEEKDAY_LABELS[day] ?? `Day ${day}`)
    : [];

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
              {coachStatus ? (
                <span data-testid="coach-status-badge">
                  <PixelBadge
                    tone={coachStatus.available ? BadgeTone.Ready : BadgeTone.NeedsYou}
                  >
                    {coachStatus.available
                      ? "Available"
                      : coachStatus.reason ?? "Unavailable"}
                  </PixelBadge>
                </span>
              ) : null}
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
              {rhythm?.started ? (
                <div className="px-list-item">
                  <div className="px-row-between">
                    <strong>Started</strong>
                    <span>{rhythm.started}</span>
                  </div>
                </div>
              ) : null}
              <div className="px-list-item">
                <div className="px-row-between">
                  <strong>Rest days</strong>
                  <span>{restDayLabels.length > 0 ? restDayLabels.join(", ") : "None"}</span>
                </div>
              </div>
              {rhythmEntries.length === 0 ? (
                <div className="px-muted">No rhythm rules configured yet.</div>
              ) : (
                <ul className="px-list">
                  {rhythmEntries.map(([exercise, rule]) => {
                    const sinceDate = rhythm?.since?.[exercise as keyof typeof rhythm.since];
                    return (
                      <li key={exercise} className="px-list-item">
                        <div className="px-row-between">
                          <strong>{exercise}</strong>
                          <PixelBadge tone={rule.per === "off" ? BadgeTone.Off : BadgeTone.Ready}>
                            {formatRhythmRule(rule)}
                          </PixelBadge>
                        </div>
                        {sinceDate ? <div className="px-muted">Since {sinceDate}</div> : null}
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          ) : activeTab === CoachConsoleTab.CheckIns ? (
            <div className="px-sidebar-stack" data-testid="coach-tab-checkins">
              {morningFocus && morningFocus.title ? (
                <PixelFrame className="px-editor-card">
                  <div className="px-row-between">
                    <strong>{morningFocus.title}</strong>
                    <PixelBadge tone={BadgeTone.Working}>{morningFocus.kind}</PixelBadge>
                  </div>
                  <div className="px-muted">Record: {morningFocus.record_id}</div>
                </PixelFrame>
              ) : (
                <div className="px-muted">No active morning check-in focus recorded today.</div>
              )}
            </div>
          ) : (
            <div className="px-sidebar-stack" data-testid="coach-tab-turns">
              {coachStatus && !coachStatus.available ? (
                <div className="px-muted" role="status">
                  Coach turns unavailable{coachStatus.reason ? `: ${coachStatus.reason}` : "."}
                </div>
              ) : null}
              {threads.length > 0 ? (
                <label className="px-form-row">
                  <span className="px-label">Thread</span>
                  <select
                    className="px-select"
                    aria-label="Coach thread"
                    value={activeThreadId}
                    onChange={(e) => void handleSelectThread(e.target.value)}
                  >
                    <option value="">New thread</option>
                    {threads.map((thread) => (
                      <option key={thread.id} value={thread.id}>
                        {thread.title || thread.id}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              <form className="px-composer-row" onSubmit={(e) => void handleSendTurn(e)}>
                <input
                  type="text"
                  className="px-input"
                  aria-label="Coach message"
                  placeholder="Write a check-in note or reflection..."
                  value={turnDraft}
                  disabled={turnBusy || coachStatus?.available !== true}
                  onChange={(e) => setTurnDraft(e.target.value)}
                />
                <PixelButton
                  type="submit"
                  variant={ButtonVariant.Primary}
                  disabled={turnBusy || !turnDraft.trim() || coachStatus?.available !== true}
                >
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
