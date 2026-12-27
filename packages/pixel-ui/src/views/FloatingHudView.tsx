import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  ButtonVariant,
  CompanionState,
  MessageKind,
  PixelIconName,
  RpgView,
  SettingsSection,
  StreamVerificationState,
} from "../types";
import {
  COMPANION_STATE_LABELS,
  CompanionPortrait,
  PixelButton,
  PixelIcon,
  PixelWaveform,
  VpnConnectivityBanner,
  stripInlineMarkdown,
} from "../components/primitives";
import { deriveCompanionState, isCompanionVoiceActive } from "./SanctumView";
import { HumanErrorKind, humanizeError, humanizeToolName } from "../lib/humanErrors";

export interface FloatingHudViewProps {
  bridge: SeraphHostBridge;
  snapshot: ChatSnapshot;
  inboxUnreadCount?: number;
}

export function FloatingHudView({ bridge, snapshot, inboxUnreadCount = 0 }: FloatingHudViewProps) {
  const [composerOpen, setComposerOpen] = useState(false);
  const [draft, setDraft] = useState("");
  const [dismissedMsgId, setDismissedMsgId] = useState<string | null>(null);
  const [resolvedApprovalIds, setResolvedApprovalIds] = useState<Set<string>>(() => new Set());
  const [approvalBusyId, setApprovalBusyId] = useState<string | null>(null);
  const [approvalError, setApprovalError] = useState<string | null>(null);
  const [mobilePaired, setMobilePaired] = useState<boolean>(() =>
    Boolean(bridge.getMobilePairingStatus),
  );
  const inputRef = useRef<HTMLInputElement | null>(null);
  const stackRef = useRef<HTMLDivElement | null>(null);
  const lastHudHeightRef = useRef<number>(0);

  const companionState = useMemo(() => deriveCompanionState(snapshot), [snapshot]);
  const isVoiceCapturing = snapshot.voiceState === CompanionState.Listening;
  const isVoiceActive = isCompanionVoiceActive(snapshot);

  const latestAgentMessage = useMemo(() => {
    for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
      const msg = snapshot.messages[i];
      if (msg.kind === MessageKind.Agent || msg.kind === MessageKind.Error) {
        return msg;
      }
    }
    return null;
  }, [snapshot.messages]);

  const visibleReply =
    latestAgentMessage && latestAgentMessage.id !== dismissedMsgId
      ? latestAgentMessage
      : null;

  const recentTools = useMemo(
    () => snapshot.messages.filter((msg) => msg.kind === MessageKind.Tool && msg.toolCard).slice(-2),
    [snapshot.messages],
  );

  const latestApproval = useMemo(() => {
    for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
      const msg = snapshot.messages[i];
      if (
        msg.kind === MessageKind.Approval
        && msg.approvalId
        && !resolvedApprovalIds.has(msg.approvalId)
      ) {
        return msg;
      }
    }
    return null;
  }, [resolvedApprovalIds, snapshot.messages]);

  useEffect(() => {
    let cancelled = false;
    void isMobilePairingActive(bridge).then((active) => {
      if (!cancelled) {
        setMobilePaired(active);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [bridge, latestApproval?.approvalId]);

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
      setResolvedApprovalIds((prev) => {
        const next = new Set(prev);
        next.add(approvalId);
        return next;
      });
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

const PROTECTED_HUD_TOOLS: ReadonlySet<string> = new Set([
  "connector.send",
  "governed_write.execute",
  "browser.forgejo-forms.v1",
]);

function isProtectedActionKind(actionKind?: string | null): boolean {
  if (!actionKind) return false;
  const normalized = actionKind.trim().toLowerCase();
  if (!normalized) return false;
  return (
    normalized.startsWith("connector.")
    || normalized.startsWith("browser.")
    || normalized.startsWith("repo.")
    || normalized.startsWith("vault.")
    || normalized.includes("send")
    || normalized.includes("delete")
    || normalized.includes("overwrite")
    || normalized.includes("remote_draft")
  );
}

  const approvalRequiresSettings = Boolean(
    latestApproval
    && (
      mobilePaired
      || !latestApproval.toolName
      || !latestApproval.toolName.trim()
      || Boolean(latestApproval.actionApprovalCard)
      || Boolean(latestApproval.payloadDigest)
      || Boolean(latestApproval.expectedPayloadDigest)
      || latestApproval.requireExactPayloadDigest === true
      || PROTECTED_HUD_TOOLS.has(latestApproval.toolName)
      || isProtectedActionKind(latestApproval.actionKind)
    ),
  );

  const handleOpenApprovalReview = async () => {
    const approvalId = latestApproval?.approvalId;
    if (bridge.expandToConsole) {
      await bridge.expandToConsole(RpgView.Sanctum);
    }
    bridge.openSettings?.(SettingsSection.Security, approvalId ?? undefined);
  };

  useEffect(() => {
    if (composerOpen) {
      void bridge.focusHudPanel?.().catch(() => {});
      inputRef.current?.focus();
    }
  }, [bridge, composerOpen]);

  useEffect(() => {
    const el = stackRef.current;
    const setHudHeight = bridge.setHudHeight;
    if (!el || !setHudHeight || typeof ResizeObserver === "undefined") {
      return;
    }
    const reportHeight = (rawHeight: number) => {
      if (!Number.isFinite(rawHeight) || rawHeight <= 0) return;
      const next = Math.ceil(rawHeight) + 40;
      if (Math.abs(next - lastHudHeightRef.current) >= 4) {
        lastHudHeightRef.current = next;
        void setHudHeight(next).catch(() => {});
      }
    };
    reportHeight(el.getBoundingClientRect().height);
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      const height = entry.contentRect?.height || el.getBoundingClientRect().height;
      reportHeight(height);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [bridge.setHudHeight]);

  const [localError, setLocalError] = useState<string | null>(null);
  const [dismissedErrorText, setDismissedErrorText] = useState<string | null>(null);
  const activeError = snapshot.voiceError || localError;
  const visibleError = activeError && activeError !== dismissedErrorText ? activeError : null;
  const humanizedError = visibleError ? humanizeError(visibleError) : null;
  const isAuthError = Boolean(
    humanizedError
    && (humanizedError.kind === HumanErrorKind.Auth || humanizedError.kind === HumanErrorKind.Forbidden),
  );
  const canRetryVoiceError = Boolean(
    humanizedError
    && humanizedError.retryable
    && (
      humanizedError.kind === HumanErrorKind.Microphone
      || humanizedError.kind === HumanErrorKind.Speech
      || /(microphone|speech|audio|capture|voice action|voice input)/i.test(humanizedError.raw)
    ),
  );
  const needsConsoleAction = Boolean(
    humanizedError && bridge.expandToConsole && !humanizedError.retryable,
  );

  useEffect(() => {
    if (!activeError) {
      setDismissedErrorText(null);
    }
  }, [activeError]);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed) return;
    setDraft("");
    setComposerOpen(false);
    setLocalError(null);
    setDismissedErrorText(null);
    try {
      await bridge.sendMessage(trimmed);
    } catch {
      setLocalError("Could not send message.");
    }
  };

  const handleVoiceToggle = async () => {
    setLocalError(null);
    setDismissedErrorText(null);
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
      setLocalError("Voice action failed.");
    }
  };

  const voiceAriaLabel = isVoiceCapturing
    ? "Stop Voice"
    : isVoiceActive
      ? "Barge In"
      : "Push to Talk";

  const handleDismissError = () => {
    if (activeError) {
      setDismissedErrorText(activeError);
    }
    setLocalError(null);
    bridge.clearVoiceError?.();
  };

  return (
    <div className="px-hud-shell" data-testid="floating-hud-view">
      <div ref={stackRef} className="px-hud-stack px-hud-pop">
        {/* Perched kinetic 6-winged marble angel emblem */}
        <div className="px-hud-stage">
          <button
            type="button"
            className={`px-hud-emblem px-hud-emblem--${companionState}`}
            aria-label={voiceAriaLabel}
            aria-pressed={isVoiceCapturing}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => void handleVoiceToggle()}
          >
            <span className="px-hud-emblem-sprite">
              <CompanionPortrait
                state={companionState}
                rms={snapshot.voiceRms}
                size={72}
                walkRangePx={0}
                paused={snapshot.hudVisible === false}
                showHalo
              />
            </span>
          </button>
        </div>

        {/* Centered Fantasy RPG medallion pill directly below the perched emblem */}
        <div className={`px-hud-pill px-hud-pill--${companionState}`}>
          <div className="px-hud-pill-body">
            {snapshot.partialTranscript ? (
              <div className="px-hud-caption-inline" data-testid="hud-partial-transcript">
                <span>{snapshot.partialTranscript}</span>
                <span className="px-hud-cursor" aria-hidden="true">▌</span>
              </div>
            ) : (
              <div className="px-hud-wave-slot">
                <PixelWaveform rms={snapshot.voiceRms} state={companionState} />
                {companionState !== CompanionState.Idle ? (
                  <span className={`px-hud-micro-state px-hud-micro-state--${companionState}`}>
                    {COMPANION_STATE_LABELS[companionState]}
                  </span>
                ) : null}
              </div>
            )}
          </div>

          <span className="px-hud-divider" aria-hidden="true" />

          <div className="px-hud-actions">
            <button
              type="button"
              className={`px-hud-mini-btn${composerOpen ? " px-hud-mini-btn--active" : ""}`}
              aria-label="Type to Seraph"
              aria-expanded={composerOpen}
              onClick={() => setComposerOpen((open) => !open)}
            >
              <PixelIcon name={PixelIconName.Keyboard} />
            </button>

            {inboxUnreadCount > 0 && bridge.expandToConsole ? (
              <button
                type="button"
                className="px-badge px-badge--needs_you"
                aria-label="Open Inbox"
                onClick={() => void bridge.expandToConsole?.(RpgView.QuestLog)}
              >
                {inboxUnreadCount}
              </button>
            ) : null}

            {bridge.expandToConsole ? (
              <button
                type="button"
                className="px-hud-mini-btn"
                aria-label="Expand to Full RPG Console"
                onClick={() => void bridge.expandToConsole?.()}
              >
                <PixelIcon name={PixelIconName.Expand} />
              </button>
            ) : null}

            {isVoiceActive || snapshot.busy ? (
              <button
                type="button"
                className="px-hud-stop-orb"
                aria-label="Barge In"
                onClick={() => void bridge.bargeIn()}
              >
                <span className="px-hud-stop-square" aria-hidden="true" />
              </button>
            ) : bridge.hideHud ? (
              <button
                type="button"
                className="px-hud-mini-btn"
                aria-label="Hide HUD"
                onClick={() => void bridge.hideHud?.()}
              >
                <PixelIcon name={PixelIconName.Close} />
              </button>
            ) : null}
          </div>
        </div>

        {/* Downward-expanding Fantasy RPG parchment scrolls (only when live content exists) */}
        {recentTools.length > 0 ? (
          <div className="px-hud-tools">
            {recentTools.map((toolMsg) => (
              <div key={toolMsg.id} className="px-hud-chip">
                <span className="px-label">
                  {humanizeToolName(toolMsg.toolCard?.toolName || "")} — {toolMsg.toolCard?.summary}
                </span>
              </div>
            ))}
          </div>
        ) : null}

        {snapshot.ttsWarning ? (
          <div
            className="px-hud-bubble px-hud-tts-toast"
            data-testid="hud-tts-warning"
            role="status"
          >
            <div className="px-hud-bubble-text">{snapshot.ttsWarning}</div>
            <button
              type="button"
              className="px-hud-mini-btn"
              aria-label="Dismiss playback warning"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => bridge.clearTtsWarning?.()}
            >
              <PixelIcon name={PixelIconName.Close} size={16} />
            </button>
          </div>
        ) : null}

        {latestApproval && latestApproval.approvalId ? (
          <div
            className="px-hud-bubble px-hud-approval"
            data-testid="hud-approval-card"
            role="region"
            aria-label="Approval requested"
          >
            <div className="px-hud-bubble-head">
              <div className="px-hud-bubble-text">
                <strong>{latestApproval.toolName || "Approval"}</strong>
                {latestApproval.content ? `: ${stripInlineMarkdown(latestApproval.content)}` : ""}
              </div>
            </div>
            {approvalError ? <div className="px-muted">{approvalError}</div> : null}
            <div className="px-hud-bubble-actions">
              {approvalRequiresSettings ? (
                <PixelButton
                  variant={ButtonVariant.Primary}
                  className="px-hud-action-btn"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => void handleOpenApprovalReview()}
                >
                  <span>Review in Settings</span>
                </PixelButton>
              ) : (
                <>
                  <PixelButton
                    variant={ButtonVariant.Primary}
                    className="px-hud-action-btn"
                    disabled={approvalBusyId === latestApproval.approvalId}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => void handleApprovalDecision(latestApproval.approvalId!, "approve")}
                  >
                    <span>Approve</span>
                  </PixelButton>
                  <PixelButton
                    variant={ButtonVariant.Danger}
                    className="px-hud-action-btn"
                    disabled={approvalBusyId === latestApproval.approvalId}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => void handleApprovalDecision(latestApproval.approvalId!, "deny")}
                  >
                    <span>Deny</span>
                  </PixelButton>
                </>
              )}
            </div>
          </div>
        ) : null}

        {visibleReply ? (
          visibleReply.verificationState === StreamVerificationState.ReceiptFailed ? (
            <div
              className="px-hud-bubble px-hud-bubble--error"
              role="alert"
              data-testid="hud-retracted-stream-message"
            >
              <div className="px-hud-bubble-text">
                <strong>Verification failed — retracted:</strong> This streamed response failed receipt verification and was retracted.
              </div>
              <button
                type="button"
                className="px-hud-mini-btn"
                aria-label="Dismiss reply"
                onClick={() => setDismissedMsgId(visibleReply.id)}
              >
                <PixelIcon name={PixelIconName.Close} size={16} />
              </button>
            </div>
          ) : (
            <div className="px-hud-bubble px-hud-bubble--reply" role="status">
              <div className="px-hud-bubble-text">{stripInlineMarkdown(visibleReply.content)}</div>
              <button
                type="button"
                className="px-hud-mini-btn"
                aria-label="Dismiss reply"
                onClick={() => setDismissedMsgId(visibleReply.id)}
              >
                <PixelIcon name={PixelIconName.Close} size={16} />
              </button>
            </div>
          )
        ) : null}

        {humanizedError ? (
          <div className="px-hud-bubble px-hud-bubble--error" role="alert">
            <div className="px-hud-bubble-head">
              <div className="px-hud-bubble-text">
                <strong>{humanizedError.title}:</strong> {humanizedError.summary}
              </div>
              <button
                type="button"
                className="px-hud-mini-btn"
                aria-label="Dismiss error"
                onMouseDown={(e) => e.preventDefault()}
                onClick={handleDismissError}
              >
                <PixelIcon name={PixelIconName.Close} size={16} />
              </button>
            </div>
            {humanizedError.raw && humanizedError.raw !== humanizedError.summary ? (
              <details className="px-muted">
                <summary style={{ cursor: "pointer" }}>Details</summary>
                <div>{humanizedError.raw}</div>
              </details>
            ) : null}
            {canRetryVoiceError || needsConsoleAction ? (
              <div className="px-hud-bubble-actions">
                {canRetryVoiceError ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    className="px-hud-action-btn"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => void handleVoiceToggle()}
                  >
                    <span>Try Again</span>
                  </PixelButton>
                ) : null}
                {needsConsoleAction ? (
                  <PixelButton
                    variant={ButtonVariant.Ghost}
                    className="px-hud-action-btn"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => void bridge.expandToConsole?.(isAuthError ? RpgView.Armory : undefined)}
                  >
                    <span>{isAuthError ? "Open System" : "Open Console"}</span>
                  </PixelButton>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}

        {composerOpen ? (
          <form
            onSubmit={(e) => void handleSubmit(e)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.stopPropagation();
                setComposerOpen(false);
              }
            }}
            className="px-hud-drawer"
          >
            <input
              ref={inputRef}
              type="text"
              className="px-input px-hud-input"
              aria-label="Ask Seraph from HUD"
              placeholder="Write to Seraph..."
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
            <PixelButton
              type="submit"
              variant={ButtonVariant.Primary}
              aria-label="Send HUD Message"
              disabled={!draft.trim()}
            >
              <PixelIcon name={PixelIconName.Send} />
            </PixelButton>
          </form>
        ) : null}

        <VpnConnectivityBanner
          vpnStatus={snapshot.vpnStatus}
          onReconnect={() => {
            void bridge.refreshVpnConnectivity?.();
            void bridge.refreshRuntimeStatus();
          }}
          onOpenArmory={bridge.expandToConsole ? () => void bridge.expandToConsole?.() : undefined}
        />
      </div>
    </div>
  );
}
