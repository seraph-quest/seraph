import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { PIXEL_BANNERS } from "../assets";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  CompanionState,
  FrameVariant,
  MessageKind,
  PixelIconName,
  type PendingApprovalItem,
} from "../types";
import {
  COMPANION_STATE_LABELS,
  CompanionPortrait,
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelRmsMeter,
} from "../components/primitives";

export interface SanctumViewProps {
  bridge: SeraphHostBridge;
  snapshot: ChatSnapshot;
}

export function deriveCompanionState(snapshot: ChatSnapshot): CompanionState {
  if (snapshot.voiceState !== CompanionState.Idle) {
    return snapshot.voiceState;
  }
  if (snapshot.voiceError) {
    return CompanionState.Alert;
  }
  if (snapshot.busy) {
    return CompanionState.Thinking;
  }
  return CompanionState.Idle;
}

function stateBadgeTone(state: CompanionState): BadgeTone {
  switch (state) {
    case CompanionState.Idle:
      return BadgeTone.Ready;
    case CompanionState.Listening:
    case CompanionState.Thinking:
    case CompanionState.Speaking:
      return BadgeTone.Working;
    case CompanionState.Alert:
      return BadgeTone.NeedsYou;
  }
}

export function SanctumView({ bridge, snapshot }: SanctumViewProps) {
  const [draft, setDraft] = useState("");
  const [approvals, setApprovals] = useState<PendingApprovalItem[]>([]);
  const [approvalBusyId, setApprovalBusyId] = useState<string | null>(null);
  const [approvalError, setApprovalError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const companionState = useMemo(() => deriveCompanionState(snapshot), [snapshot]);
  const isVoiceCapturing = snapshot.voiceState === CompanionState.Listening;
  const isVoiceActive =
    snapshot.voiceState === CompanionState.Listening
    || snapshot.voiceState === CompanionState.Thinking
    || snapshot.voiceState === CompanionState.Speaking;

  const loadApprovals = useCallback(async () => {
    try {
      const resp = await bridge.apiFetch("/api/approvals/pending?limit=10", {
        cache: "no-store",
      });
      if (!resp.ok) return;
      const data: unknown = await resp.json();
      if (Array.isArray(data)) {
        setApprovals(data as PendingApprovalItem[]);
      }
    } catch {
      // Non-fatal background refresh failure.
    }
  }, [bridge]);

  useEffect(() => {
    void loadApprovals();
  }, [loadApprovals, snapshot.messages.length]);

  const handleApprovalDecision = async (approvalId: string, decision: "approve" | "deny") => {
    setApprovalBusyId(approvalId);
    setApprovalError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/approvals/${encodeURIComponent(approvalId)}/${decision}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        },
      );
      if (!resp.ok) {
        setApprovalError(`Approval ${decision} failed (${resp.status}).`);
        return;
      }
      const payload = (await resp.json().catch(() => null)) as { resume_message?: unknown } | null;
      await loadApprovals();
      if (
        decision === "approve"
        && payload
        && typeof payload.resume_message === "string"
        && payload.resume_message.trim()
      ) {
        await bridge.sendMessage(payload.resume_message);
      }
    } catch {
      setApprovalError(`Approval ${decision} failed due to a network error.`);
    } finally {
      setApprovalBusyId(null);
    }
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed) return;
    setDraft("");
    setActionError(null);
    try {
      await bridge.sendMessage(trimmed);
    } catch {
      setActionError("Could not send message.");
    }
  };

  const handleVoiceToggle = async () => {
    setActionError(null);
    try {
      if (isVoiceCapturing) {
        await bridge.stopVoiceInput();
        return;
      }
      if (isVoiceActive) {
        await bridge.bargeIn();
        return;
      }
      await bridge.startVoiceInput();
    } catch {
      setActionError("Voice control failed.");
    }
  };

  return (
    <div className="px-sanctum-grid" data-testid="sanctum-view">
      <aside className="px-sidebar-stack">
        <PixelFrame variant={FrameVariant.Gold} className="px-companion-plaque">
          <div className="px-companion-shrine">
            <img
              src={PIXEL_BANNERS.sunlit}
              alt=""
              className="px-sprite px-shrine-banner px-shrine-banner--sunlit"
            />
            <img
              src={PIXEL_BANNERS.starlight}
              alt=""
              className="px-sprite px-shrine-banner px-shrine-banner--starlight"
            />
            <div className="px-shrine-guardian">
              <CompanionPortrait
                state={approvals.length > 0 && companionState === CompanionState.Idle ? CompanionState.Alert : companionState}
                rms={snapshot.voiceRms}
                size={128}
              />
            </div>
          </div>
          <div className="px-title">Seraph</div>
          <div className="px-row-gap">
            <PixelBadge tone={stateBadgeTone(companionState)}>
              {COMPANION_STATE_LABELS[companionState]}
            </PixelBadge>
            <PixelRmsMeter rms={snapshot.voiceRms} active={isVoiceActive} />
          </div>
          <PixelBadge tone={snapshot.runtimeStatus.ready ? BadgeTone.Ready : BadgeTone.NeedsYou}>
            {snapshot.runtimeStatus.label}
          </PixelBadge>
          {snapshot.runtimeStatus.detail ? (
            <div className="px-muted">{snapshot.runtimeStatus.detail}</div>
          ) : null}
          <PixelBadge tone={snapshot.connected ? BadgeTone.Ready : BadgeTone.Off}>
            {snapshot.connected ? "WS Connected" : "WS Offline"}
          </PixelBadge>
        </PixelFrame>

        <PixelFrame className="px-card">
          <div className="px-row-between">
            <span className="px-label">Sessions</span>
            <PixelButton
              variant={ButtonVariant.Secondary}
              onClick={() => bridge.newSession()}
            >
              <PixelIcon name={PixelIconName.Plus} />
              <span>New</span>
            </PixelButton>
          </div>
          <label className="px-label" htmlFor="px-session-select">
            Active Thread
          </label>
          <select
            id="px-session-select"
            className="px-select"
            value={snapshot.sessionId ?? ""}
            onChange={(e) => {
              if (e.target.value) {
                void bridge.selectSession(e.target.value);
              }
            }}
          >
            <option value="">Current / New Session</option>
            {snapshot.sessions.map((session) => (
              <option key={session.id} value={session.id}>
                {session.title || "Untitled Session"}
              </option>
            ))}
          </select>
        </PixelFrame>
      </aside>

      <section className="px-chat-column">
        {approvals.length > 0 ? (
          <PixelFrame variant={FrameVariant.Alert} className="px-card" data-testid="pending-approvals-bar">
            <div className="px-row-between">
              <span className="px-label">Pending Approvals ({approvals.length})</span>
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadApprovals()}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Refresh</span>
              </PixelButton>
            </div>
            {approvalError ? <div className="px-muted">{approvalError}</div> : null}
            <ul className="px-list">
              {approvals.map((item) => (
                <li key={item.id} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{item.tool_name}</strong>
                    <PixelBadge tone={BadgeTone.NeedsYou}>{item.risk_level}</PixelBadge>
                  </div>
                  {item.summary ? <div className="px-muted">{item.summary}</div> : null}
                  <div className="px-row-gap">
                    {item.tool_name === "connector.send" || item.tool_name === "browser.forgejo-forms.v1" ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        onClick={() => bridge.openSettings?.(item.tool_name === "connector.send" ? "connectors" : "integrations")}
                      >
                        <PixelIcon name={PixelIconName.Settings} />
                        <span>Review in Settings</span>
                      </PixelButton>
                    ) : (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={approvalBusyId === item.id}
                        onClick={() => void handleApprovalDecision(item.id, "approve")}
                      >
                        <PixelIcon name={PixelIconName.Check} />
                        <span>Approve</span>
                      </PixelButton>
                    )}
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      disabled={approvalBusyId === item.id}
                      onClick={() => void handleApprovalDecision(item.id, "deny")}
                    >
                      <PixelIcon name={PixelIconName.Close} />
                      <span>Deny</span>
                    </PixelButton>
                  </div>
                </li>
              ))}
            </ul>
          </PixelFrame>
        ) : null}

        <PixelFrame variant={FrameVariant.Recessed} className="px-chat-stream" role="log" aria-live="polite">
          {snapshot.messages.length === 0 ? (
            <div className="px-muted">
              Seraph Sanctum ready — speak or write anytime. Your quests, check-ins, and tools flow together in one unified thread.
            </div>
          ) : (
            snapshot.messages.map((msg) => {
              if (msg.kind === MessageKind.Tool && msg.toolCard) {
                return (
                  <details key={msg.id} className="px-tool-card" data-testid="tool-stream-card">
                    <summary className="px-tool-card-summary px-label">
                      <span>
                        [{msg.toolCard.toolName}] {msg.toolCard.summary}
                      </span>
                      <PixelBadge
                        tone={
                          msg.toolCard.status === "error"
                            ? BadgeTone.Blocked
                            : msg.toolCard.status === "running"
                              ? BadgeTone.Working
                              : BadgeTone.Ready
                        }
                      >
                        {msg.toolCard.status}
                      </PixelBadge>
                    </summary>
                    {msg.content ? <p className="px-msg-body">{msg.content}</p> : null}
                  </details>
                );
              }
              const msgClass =
                msg.kind === MessageKind.User
                  ? "px-msg px-msg--user"
                  : msg.kind === MessageKind.Error
                    ? "px-msg px-msg--error"
                    : "px-msg px-msg--agent";
              return (
                <article key={msg.id} className={msgClass}>
                  <header className="px-msg-meta px-label">
                    <span>{msg.kind === MessageKind.User ? "Operator" : msg.kind === MessageKind.Error ? "Blocked" : "Seraph"}</span>
                    <span>{new Date(msg.timestamp).toLocaleTimeString()}</span>
                  </header>
                  <p className="px-msg-body">{msg.content}</p>
                  {msg.kind === MessageKind.Error && msg.settingsSection && bridge.openSettings ? (
                    <div>
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        onClick={() => bridge.openSettings?.(msg.settingsSection)}
                      >
                        <PixelIcon name={PixelIconName.Settings} />
                        <span>Open Settings</span>
                      </PixelButton>
                    </div>
                  ) : null}
                </article>
              );
            })
          )}
        </PixelFrame>

        <PixelFrame className="px-composer">
          {snapshot.partialTranscript ? (
            <div className="px-muted" data-testid="voice-partial-transcript">
              Hearing: {snapshot.partialTranscript}
            </div>
          ) : null}
          {snapshot.voiceError || actionError ? (
            <div className="px-muted" role="alert">
              {snapshot.voiceError || actionError}
            </div>
          ) : null}
          <form onSubmit={(e) => void handleSubmit(e)} className="px-composer-row">
            <PixelButton
              variant={isVoiceCapturing ? ButtonVariant.Danger : ButtonVariant.Secondary}
              aria-label={isVoiceCapturing ? "Stop Listening" : "Push to Talk"}
              onClick={() => void handleVoiceToggle()}
            >
              <PixelIcon name={isVoiceCapturing ? PixelIconName.MicOff : PixelIconName.Mic} />
              <span>{isVoiceCapturing ? "Stop" : "Voice"}</span>
            </PixelButton>
            <PixelButton
              variant={ButtonVariant.Ghost}
              aria-label={snapshot.speakEnabled ? "Mute Speech Output" : "Enable Speech Output"}
              onClick={() => void bridge.setSpeakEnabled(!snapshot.speakEnabled)}
            >
              <PixelIcon name={snapshot.speakEnabled ? PixelIconName.Speaker : PixelIconName.SpeakerOff} />
            </PixelButton>
            {isVoiceActive || snapshot.busy ? (
              <PixelButton
                variant={ButtonVariant.Danger}
                aria-label="Barge In"
                onClick={() => void bridge.bargeIn()}
              >
                <PixelIcon name={PixelIconName.Stop} />
              </PixelButton>
            ) : null}
            <input
              type="text"
              className="px-input"
              aria-label="Message Seraph"
              placeholder="Ask Seraph or press Voice..."
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
            <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={!draft.trim()}>
              <PixelIcon name={PixelIconName.Send} />
              <span>Send</span>
            </PixelButton>
          </form>
        </PixelFrame>
      </section>
    </div>
  );
}
