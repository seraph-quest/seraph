import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  CockpitOverlayMode,
  CompanionState,
  FrameVariant,
  LowRiskActionKind,
  MessageKind,
  PixelIconName,
  SettingsSection,
  StreamVerificationState,
  type ActionApprovalDecisionOptions,
  type CapturePreview,
  type OfflineVoiceDraft,
  type PendingApprovalItem,
  type SessionLowRiskGrantMetadata,
  type SessionLowRiskGrantStatus,
  type VoiceMetadataItem,
} from "../types";
import {
  describeVoiceItem,
  formatVoiceOptionLabel,
  getVoiceLanguageMismatchWarning,
  samplePhraseForLanguage,
} from "../lib/voiceCatalog";
import { humanizeError, humanizeToolName } from "../lib/humanErrors";
import {
  COMPANION_STATE_LABELS,
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelInput,
  PixelMarkdown,
  PixelRmsMeter,
  PixelSelect,
  stripInlineMarkdown,
} from "../components/primitives";
import {
  ActionApprovalCard,
  SessionLowRiskOptIn,
  isLowRiskGrantActionEligible,
} from "../components/ActionApprovalCard";
import { DockablePanel } from "../components/DockablePanel";

export interface SanctumViewProps {
  bridge: SeraphHostBridge;
  snapshot: ChatSnapshot;
  overlayMode?: CockpitOverlayMode;
  focusComposerToken?: number;
  onFocusComposerConsumed?: () => void;
  onRequestOverlayMode?: (mode: CockpitOverlayMode) => void;
  onPendingApprovalsChange?: (count: number) => void;
  onOpenArmory?: () => void;
  prefillDraft?: string | null;
  onPrefillConsumed?: () => void;
}

export function deriveCompanionState(snapshot: ChatSnapshot): CompanionState {
  if (snapshot.voiceError) {
    return CompanionState.Alert;
  }
  if (snapshot.voiceState !== CompanionState.Idle) {
    return snapshot.voiceState;
  }
  if (snapshot.busy) {
    return CompanionState.Thinking;
  }
  return CompanionState.Idle;
}

export function isCompanionVoiceActive(snapshot: ChatSnapshot): boolean {
  return (
    !snapshot.voiceError
    && (
      snapshot.voiceState === CompanionState.Listening
      || snapshot.voiceState === CompanionState.Thinking
      || snapshot.voiceState === CompanionState.Speaking
    )
  );
}

export function isNonRetryableVoiceError(message: string): boolean {
  return !humanizeError(message).retryable;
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

const FALLBACK_TTS_VOICES = [
  "af_heart",
  "bm_george",
  "ff_siwis",
  "ef_dora",
  "em_alex",
  "if_sara",
  "pf_dora",
  "jf_alpha",
  "zf_xiaobei",
];

const TTS_SPEED_OPTIONS: ReadonlyArray<{ value: number; label: string }> = [
  { value: 0.75, label: "0.75×" },
  { value: 0.9, label: "0.9×" },
  { value: 1.0, label: "1.0×" },
  { value: 1.15, label: "1.15×" },
  { value: 1.3, label: "1.3×" },
  { value: 1.5, label: "1.5×" },
  { value: 1.75, label: "1.75×" },
  { value: 2.0, label: "2.0×" },
];

const VOICE_LANGUAGE_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: "auto", label: "Auto" },
  { value: "en", label: "EN" },
  { value: "fr", label: "FR" },
  { value: "es", label: "ES" },
  { value: "it", label: "IT" },
  { value: "pt", label: "PT" },
  { value: "ja", label: "JA" },
  { value: "zh", label: "ZH" },
  { value: "pl", label: "PL (STT)" },
  { value: "de", label: "DE (STT)" },
];

const QUICK_START_PROMPTS: ReadonlyArray<{ label: string; prompt: string }> = [
  { label: "Morning check-in", prompt: "Run a quick morning check-in and help me pick my top focus today." },
  { label: "Review active goals", prompt: "Review my active goals and tell me what needs attention next." },
  { label: "What do you remember?", prompt: "Summarize what you currently remember about my priorities and preferences." },
  { label: "Plan my week", prompt: "Help me shape a realistic plan for this week based on my active goals." },
];

function renderVerificationBadge(state?: StreamVerificationState | string | null) {
  switch (state) {
    case StreamVerificationState.UnverifiedStream:
      return <PixelBadge tone={BadgeTone.NeedsYou}>Unverified stream</PixelBadge>;
    case StreamVerificationState.ReceiptVerified:
      return <PixelBadge tone={BadgeTone.Ready}>Receipt verified</PixelBadge>;
    case StreamVerificationState.ReceiptFailed:
      return <PixelBadge tone={BadgeTone.Blocked}>Verification failed — retracted</PixelBadge>;
    default:
      return null;
  }
}

export function SanctumView({
  bridge,
  snapshot,
  overlayMode = CockpitOverlayMode.Companion,
  focusComposerToken = 0,
  onFocusComposerConsumed,
  onRequestOverlayMode,
  onPendingApprovalsChange,
  onOpenArmory,
  prefillDraft = null,
  onPrefillConsumed,
}: SanctumViewProps) {
  const [draft, setDraft] = useState("");
  const [capturePreview, setCapturePreview] = useState<CapturePreview | null>(null);
  const [captureBusy, setCaptureBusy] = useState(false);
  const [offlineDrafts, setOfflineDrafts] = useState<OfflineVoiceDraft[]>([]);
  const [draftBusyId, setDraftBusyId] = useState<string | null>(null);
  const [approvals, setApprovals] = useState<PendingApprovalItem[]>([]);
  const [resolvedApprovalIds, setResolvedApprovalIds] = useState<Set<string>>(() => new Set());
  const [mobilePaired, setMobilePaired] = useState<boolean>(() =>
    Boolean(bridge.getMobilePairingStatus),
  );
  const [approvalBusyId, setApprovalBusyId] = useState<string | null>(null);
  const [approvalErrors, setApprovalErrors] = useState<Record<string, string>>({});
  const [activeSessionGrant, setActiveSessionGrant] = useState<SessionLowRiskGrantMetadata | null>(null);
  const [sessionGrantBusy, setSessionGrantBusy] = useState(false);
  const [sessionGrantError, setSessionGrantError] = useState<string | null>(null);
  const [sessionGrantOptIns, setSessionGrantOptIns] = useState<
    Record<string, { remember: boolean; noteVaultRoot: string }>
  >({});

  const updateSessionGrantOptIn = useCallback(
    (approvalId: string, patch: Partial<{ remember: boolean; noteVaultRoot: string }>) => {
      setSessionGrantOptIns((prev) => {
        const existing = prev[approvalId] ?? { remember: false, noteVaultRoot: "" };
        return {
          ...prev,
          [approvalId]: { ...existing, ...patch },
        };
      });
    },
    [],
  );

  const buildLowRiskApproveOptions = useCallback(
    (approvalId: string, actionKind: string | null | undefined): ActionApprovalDecisionOptions | undefined => {
      const optIn = sessionGrantOptIns[approvalId];
      if (!optIn?.remember || !actionKind) return undefined;
      const trimmedRoot = optIn.noteVaultRoot.trim();
      return {
        activateSessionGrant: true,
        allowedActions: [actionKind as LowRiskActionKind],
        ...(actionKind === LowRiskActionKind.BoundedLocalNoteAppend && trimmedRoot
          ? { noteVaultRoot: trimmedRoot }
          : {}),
      };
    },
    [sessionGrantOptIns],
  );
  const [actionError, setActionError] = useState<string | null>(null);
  const [inlinePassword, setInlinePassword] = useState("");
  const [inlineAuthBusy, setInlineAuthBusy] = useState(false);
  const [inlineAuthMessage, setInlineAuthMessage] = useState<string | null>(null);
  const [retryingConnection, setRetryingConnection] = useState(false);
  const [availableVoices, setAvailableVoices] = useState<string[]>(FALLBACK_TTS_VOICES);
  const [voiceMetadata, setVoiceMetadata] = useState<VoiceMetadataItem[]>([]);
  const [voiceSidecarReady, setVoiceSidecarReady] = useState(false);
  const [sampleBusy, setSampleBusy] = useState(false);
  const [voiceTrayOpen, setVoiceTrayOpen] = useState(false);
  const [editingMsgId, setEditingMsgId] = useState<string | null>(null);
  const [editingDraft, setEditingDraft] = useState("");
  const errorBoxRef = useRef<HTMLDivElement | null>(null);
  const composerInputRef = useRef<HTMLInputElement | null>(null);
  const chatStreamRef = useRef<HTMLDivElement | null>(null);
  const pinnedToBottomRef = useRef(true);
  const [showJumpLatest, setShowJumpLatest] = useState(false);
  const sampleAudioRef = useRef<HTMLAudioElement | null>(null);
  const sampleUrlRef = useRef<string | null>(null);
  const mountedRef = useRef(true);

  const supportsVoiceSettings = Boolean(bridge.setVoiceSettings || bridge.updateHudConfig);
  const selectedTtsVoice = snapshot.ttsVoice || "af_heart";
  const selectedTtsSpeed =
    typeof snapshot.ttsSpeed === "number" && Number.isFinite(snapshot.ttsSpeed)
      ? snapshot.ttsSpeed
      : 1.0;
  const selectedVoiceLanguage = snapshot.voiceLanguage || "auto";

  const voiceOptions = useMemo(() => {
    if (availableVoices.includes(selectedTtsVoice)) {
      return availableVoices;
    }
    return [selectedTtsVoice, ...availableVoices];
  }, [availableVoices, selectedTtsVoice]);

  const voiceMismatchWarning = useMemo(
    () => getVoiceLanguageMismatchWarning(selectedTtsVoice, selectedVoiceLanguage, voiceMetadata),
    [selectedTtsVoice, selectedVoiceLanguage, voiceMetadata],
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (sampleAudioRef.current) {
        sampleAudioRef.current.pause();
        sampleAudioRef.current = null;
      }
      if (sampleUrlRef.current) {
        URL.revokeObjectURL(sampleUrlRef.current);
        sampleUrlRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!supportsVoiceSettings) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/voice/status", { cache: "no-store" });
        if (!resp.ok || cancelled) {
          if (!cancelled) setVoiceSidecarReady(false);
          return;
        }
        const payload = (await resp.json().catch(() => null)) as {
          available?: unknown;
          voices?: unknown;
          voice_metadata?: unknown;
        } | null;
        if (cancelled) return;
        if (!payload) {
          setVoiceSidecarReady(false);
          return;
        }
        setVoiceSidecarReady(payload.available === true);
        if (Array.isArray(payload.voice_metadata)) {
          setVoiceMetadata(payload.voice_metadata as VoiceMetadataItem[]);
        }
        if (Array.isArray(payload.voices)) {
          const filtered = payload.voices.filter(
            (item): item is string => typeof item === "string" && item.trim().length > 0,
          );
          if (filtered.length > 0) {
            setAvailableVoices(filtered);
          }
        }
      } catch {
        if (!cancelled) setVoiceSidecarReady(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, supportsVoiceSettings, snapshot.connected]);

  const handleHearVoiceSample = async () => {
    if (!voiceSidecarReady || sampleBusy) return;
    setSampleBusy(true);
    setActionError(null);
    const effectiveLang =
      selectedVoiceLanguage === "auto"
        ? describeVoiceItem(selectedTtsVoice, voiceMetadata).primary_locale
        : selectedVoiceLanguage;
    const text = samplePhraseForLanguage(effectiveLang);
    try {
      if (bridge.previewVoiceSample) {
        await bridge.previewVoiceSample({
          text,
          voice: selectedTtsVoice,
          speed: selectedTtsSpeed,
          language: selectedVoiceLanguage === "auto" ? undefined : selectedVoiceLanguage,
        });
      } else {
        const resp = await bridge.apiFetch("/api/voice/tts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            text,
            voice: selectedTtsVoice,
            speed: selectedTtsSpeed,
            ...(selectedVoiceLanguage !== "auto" ? { language: selectedVoiceLanguage } : {}),
          }),
        });
        if (!resp.ok) {
          throw new Error(`Voice sample unavailable (HTTP ${resp.status}).`);
        }
        const blob = await resp.blob();
        if (!mountedRef.current) return;
        if (sampleAudioRef.current) {
          sampleAudioRef.current.pause();
        }
        if (sampleUrlRef.current) {
          URL.revokeObjectURL(sampleUrlRef.current);
        }
        const url = URL.createObjectURL(blob);
        sampleUrlRef.current = url;
        const audio = new Audio(url);
        sampleAudioRef.current = audio;
        const cleanup = () => {
          if (sampleUrlRef.current === url) {
            URL.revokeObjectURL(url);
            sampleUrlRef.current = null;
          }
        };
        audio.addEventListener("ended", cleanup, { once: true });
        audio.addEventListener("error", cleanup, { once: true });
        try {
          await audio.play();
        } catch (err) {
          cleanup();
          throw err;
        }
      }
    } catch {
      setActionError("Could not play voice sample.");
    } finally {
      setSampleBusy(false);
    }
  };

  const applyVoiceSettings = async (patch: {
    ttsVoice?: string;
    ttsSpeed?: number;
    voiceLanguage?: string;
  }) => {
    setActionError(null);
    try {
      if (bridge.setVoiceSettings) {
        await bridge.setVoiceSettings(patch);
      } else if (bridge.updateHudConfig) {
        await bridge.updateHudConfig(patch);
      }
    } catch {
      setActionError("Could not update voice settings.");
    }
  };

  const companionState = useMemo(() => deriveCompanionState(snapshot), [snapshot]);
  const effectiveCompanionState =
    approvals.length > 0 && companionState === CompanionState.Idle
      ? CompanionState.Alert
      : companionState;
  const isVoiceCapturing = snapshot.voiceState === CompanionState.Listening;
  const isVoiceActive = isCompanionVoiceActive(snapshot);

  const loadApprovals = useCallback(async () => {
    try {
      const paired = await isMobilePairingActive(bridge);
      setMobilePaired(paired);
      if (paired) {
        setApprovals([]);
        setActiveSessionGrant(null);
        setSessionGrantError(null);
        return;
      }
      const [pendingResult, grantResult] = await Promise.allSettled([
        bridge.apiFetch("/api/approvals/pending?limit=10", {
          cache: "no-store",
        }),
        bridge.apiFetch("/api/approvals/session-grants", {
          cache: "no-store",
        }),
      ]);
      if (pendingResult.status === "fulfilled" && pendingResult.value.ok) {
        const data: unknown = await pendingResult.value.json();
        if (Array.isArray(data)) {
          setApprovals(data as PendingApprovalItem[]);
        }
      }
      if (grantResult.status === "fulfilled") {
        if (!grantResult.value.ok) {
          setActiveSessionGrant(null);
        } else {
          const grantPayload = (await grantResult.value.json().catch(() => null)) as
            | Partial<SessionLowRiskGrantStatus>
            | null;
          if (grantPayload?.active === true && grantPayload.grant) {
            setActiveSessionGrant(grantPayload.grant);
          } else {
            setActiveSessionGrant(null);
          }
        }
      }
    } catch {
      // Non-fatal background refresh failure.
    }
  }, [bridge]);

  useEffect(() => {
    void loadApprovals();
  }, [loadApprovals, snapshot.messages.length]);

  useEffect(() => {
    onPendingApprovalsChange?.(approvals.length);
  }, [approvals.length, onPendingApprovalsChange]);

  useEffect(() => {
    if (focusComposerToken > 0) {
      composerInputRef.current?.focus();
      onFocusComposerConsumed?.();
    }
  }, [focusComposerToken, onFocusComposerConsumed]);

  useEffect(() => {
    if (prefillDraft) {
      setDraft(prefillDraft);
      onPrefillConsumed?.();
      composerInputRef.current?.focus();
    }
  }, [onPrefillConsumed, prefillDraft]);

  const loadOfflineDrafts = useCallback(async () => {
    if (!bridge.listOfflineDrafts) return;
    try {
      const items = await bridge.listOfflineDrafts();
      setOfflineDrafts(Array.isArray(items) ? items : []);
    } catch {
      setActionError("Could not unlock offline drafts — check device keychain or clear the damaged draft store.");
    }
  }, [bridge]);

  useEffect(() => {
    void loadOfflineDrafts();
  }, [loadOfflineDrafts]);

  const handleCaptureRegion = async () => {
    if (!bridge.captureRegionPreview) return;
    setCaptureBusy(true);
    setActionError(null);
    try {
      const preview = await bridge.captureRegionPreview();
      if (preview) {
        setCapturePreview(preview);
      }
    } catch {
      setActionError("Region capture blocked or unavailable.");
    } finally {
      setCaptureBusy(false);
    }
  };

  const handleConfirmCaptureUpload = async () => {
    if (!capturePreview || !bridge.confirmCaptureUpload) return;
    setCaptureBusy(true);
    setActionError(null);
    try {
      await bridge.confirmCaptureUpload(capturePreview.capture_token);
      setCapturePreview(null);
    } catch {
      setActionError("Could not upload capture — verify edge pairing and screen analysis.");
    } finally {
      setCaptureBusy(false);
    }
  };

  const handleDiscardCapture = async () => {
    if (!capturePreview) return;
    const token = capturePreview.capture_token;
    setCapturePreview(null);
    if (bridge.discardCapturePreview) {
      await bridge.discardCapturePreview(token).catch(() => {});
    }
  };

  const handleSaveOfflineDraft = async () => {
    const trimmed = draft.trim();
    if (!trimmed || !bridge.enqueueOfflineDraft) return;
    setActionError(null);
    try {
      await bridge.enqueueOfflineDraft(trimmed, snapshot.sessionId);
      setDraft("");
      await loadOfflineDrafts();
    } catch {
      setActionError("Could not save offline draft.");
    }
  };

  const handleReplayDraft = async (clientMsgId: string) => {
    if (!bridge.replayOfflineDraft) return;
    setDraftBusyId(clientMsgId);
    setActionError(null);
    try {
      await bridge.replayOfflineDraft(clientMsgId);
      await loadOfflineDrafts();
    } catch {
      setActionError("Still offline — draft kept safely in queue.");
    } finally {
      setDraftBusyId(null);
    }
  };

  const handleDiscardDraft = async (clientMsgId: string) => {
    if (!bridge.discardOfflineDraft) return;
    setDraftBusyId(clientMsgId);
    setActionError(null);
    try {
      await bridge.discardOfflineDraft(clientMsgId);
      await loadOfflineDrafts();
    } catch {
      setActionError("Could not discard offline draft.");
    } finally {
      setDraftBusyId(null);
    }
  };

  useEffect(() => {
    if (snapshot.busy || isVoiceActive) {
      setEditingMsgId(null);
      setEditingDraft("");
    }
  }, [isVoiceActive, snapshot.busy]);

  const handleRevokeSessionGrant = async () => {
    setSessionGrantBusy(true);
    setSessionGrantError(null);
    try {
      const resp = await bridge.apiFetch("/api/approvals/session-grants", {
        method: "DELETE",
      });
      if (!resp.ok) {
        setSessionGrantError(`Could not revoke session grant (${resp.status}).`);
        return;
      }
      setActiveSessionGrant(null);
    } catch {
      setSessionGrantError("Could not revoke session grant due to a network error.");
    } finally {
      setSessionGrantBusy(false);
    }
  };

  const handleApprovalDecision = async (
    approvalId: string,
    decision: "approve" | "deny",
    expectedPayloadDigest?: string,
    options?: ActionApprovalDecisionOptions,
  ) => {
    setApprovalBusyId(approvalId);
    setApprovalErrors((prev) => {
      if (!(approvalId in prev)) return prev;
      const next = { ...prev };
      delete next[approvalId];
      return next;
    });
    try {
      const requestBody: Record<string, unknown> = {};
      if (decision === "approve") {
        if (expectedPayloadDigest) {
          requestBody.payload_digest = expectedPayloadDigest;
        }
        if (options?.activateSessionGrant) {
          requestBody.activate_session_grant = true;
          if (options.allowedActions && options.allowedActions.length > 0) {
            requestBody.allowed_actions = options.allowedActions;
          }
          if (options.noteVaultRoot?.trim()) {
            requestBody.note_vault_root = options.noteVaultRoot.trim();
          }
        }
      }
      const resp = await bridge.apiFetch(
        `/api/approvals/${encodeURIComponent(approvalId)}/${decision}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(requestBody),
        },
      );
      if (!resp.ok) {
        setApprovalErrors((prev) => ({
          ...prev,
          [approvalId]: `Approval ${decision} failed (${resp.status}).`,
        }));
        return;
      }
      const payload = (await resp.json().catch(() => null)) as {
        resume_message?: unknown;
        session_grant?: SessionLowRiskGrantMetadata | null;
      } | null;
      if (decision === "approve" && payload?.session_grant && typeof payload.session_grant === "object") {
        setActiveSessionGrant(payload.session_grant);
        setSessionGrantError(null);
      }
      setResolvedApprovalIds((prev) => {
        const next = new Set(prev);
        next.add(approvalId);
        return next;
      });
      setSessionGrantOptIns((prev) => {
        if (!(approvalId in prev)) return prev;
        const next = { ...prev };
        delete next[approvalId];
        return next;
      });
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
      setApprovalErrors((prev) => ({
        ...prev,
        [approvalId]: `Approval ${decision} failed due to a network error.`,
      }));
    } finally {
      setApprovalBusyId(null);
    }
  };

  const handleQuickPromptClick = async (prompt: string) => {
    setActionError(null);
    try {
      await bridge.sendMessage(prompt);
    } catch {
      setActionError("Could not send message.");
    }
  };

  const handleChatScroll = useCallback(() => {
    const el = chatStreamRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const pinned = distanceFromBottom <= 48;
    pinnedToBottomRef.current = pinned;
    setShowJumpLatest((prev) => (prev === !pinned ? prev : !pinned));
  }, []);

  const scrollChatToBottom = useCallback((smooth = true) => {
    const el = chatStreamRef.current;
    if (!el) return;
    if (typeof el.scrollTo === "function") {
      el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    } else {
      el.scrollTop = el.scrollHeight;
    }
    pinnedToBottomRef.current = true;
    setShowJumpLatest(false);
  }, []);

  const lastMessageContentLen = snapshot.messages.length > 0
    ? snapshot.messages[snapshot.messages.length - 1]?.content.length ?? 0
    : 0;

  useEffect(() => {
    pinnedToBottomRef.current = true;
    setShowJumpLatest(false);
    const el = chatStreamRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [snapshot.sessionId]);

  useEffect(() => {
    if (pinnedToBottomRef.current) {
      const el = chatStreamRef.current;
      if (el) {
        el.scrollTop = el.scrollHeight;
      }
    } else if (snapshot.messages.length > 0) {
      setShowJumpLatest(true);
    }
  }, [snapshot.messages.length, lastMessageContentLen]);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed || snapshot.busy) return;
    setDraft("");
    setActionError(null);
    pinnedToBottomRef.current = true;
    setShowJumpLatest(false);
    try {
      await bridge.sendMessage(trimmed);
    } catch {
      setActionError("Could not send message.");
    }
  };

  const handleSpeakClick = async () => {
    setActionError(null);
    try {
      await bridge.startVoiceInput();
    } catch {
      setActionError("Voice control failed.");
    }
  };

  const handleSendVoiceClick = async () => {
    setActionError(null);
    try {
      await bridge.stopVoiceInput();
    } catch {
      setActionError("Voice control failed.");
    }
  };

  const handleStopOrCancel = async () => {
    setActionError(null);
    try {
      await bridge.bargeIn();
    } catch {
      setActionError("Voice control failed.");
    }
  };

  const handleInlineSignIn = async (event: FormEvent) => {
    event.preventDefault();
    if (!bridge.desktopLogin || !inlinePassword) return;
    setInlineAuthBusy(true);
    setInlineAuthMessage(null);
    try {
      const ok = await bridge.desktopLogin(inlinePassword);
      setInlinePassword("");
      if (ok) {
        await bridge.refreshRuntimeStatus();
      } else {
        setInlineAuthMessage("Incorrect password. Please try again.");
      }
    } catch {
      setInlineAuthMessage("Sign-in failed. Check Host Settings in System.");
    } finally {
      setInlineAuthBusy(false);
    }
  };

  const handleRetryConnection = async () => {
    setRetryingConnection(true);
    try {
      await bridge.refreshRuntimeStatus();
    } finally {
      setRetryingConnection(false);
    }
  };

  const showSignInCard =
    !snapshot.runtimeStatus.ready
    && Boolean(bridge.desktopLogin)
    && /sign in|401|403/i.test(snapshot.runtimeStatus.label);

  const statusBadgeEl = (
    <div className="px-row-gap">
      {effectiveCompanionState === CompanionState.Alert ? (
        <button
          type="button"
          className="px-badge-btn"
          title={snapshot.voiceError || "Inspect what needs attention"}
          onClick={() => {
            if (!snapshot.runtimeStatus.ready && onOpenArmory && !snapshot.voiceError) {
              onOpenArmory();
              return;
            }
            errorBoxRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
          }}
        >
          <PixelBadge tone={stateBadgeTone(effectiveCompanionState)}>
            {COMPANION_STATE_LABELS[effectiveCompanionState]}
          </PixelBadge>
        </button>
      ) : !snapshot.connected ? (
        onOpenArmory ? (
          <button
            type="button"
            className="px-badge-btn"
            title={snapshot.runtimeStatus.detail || snapshot.runtimeStatus.label || "Host is offline"}
            onClick={onOpenArmory}
          >
            <PixelBadge tone={BadgeTone.Blocked}>Offline</PixelBadge>
          </button>
        ) : (
          <PixelBadge tone={BadgeTone.Blocked}>Offline</PixelBadge>
        )
      ) : !snapshot.runtimeStatus.ready && effectiveCompanionState === CompanionState.Idle ? (
        onOpenArmory ? (
          <button
            type="button"
            className="px-badge-btn"
            title={snapshot.runtimeStatus.detail || "Check setup in System"}
            onClick={onOpenArmory}
          >
            <PixelBadge tone={BadgeTone.NeedsYou}>
              {snapshot.runtimeStatus.label || "Setup Needed"}
            </PixelBadge>
          </button>
        ) : (
          <PixelBadge tone={BadgeTone.NeedsYou}>
            {snapshot.runtimeStatus.label || "Setup Needed"}
          </PixelBadge>
        )
      ) : (
        <PixelBadge tone={stateBadgeTone(effectiveCompanionState)}>
          {COMPANION_STATE_LABELS[effectiveCompanionState]}
        </PixelBadge>
      )}
      {isVoiceActive && snapshot.connected && !showSignInCard ? (
        <PixelRmsMeter rms={snapshot.voiceRms} active />
      ) : null}
    </div>
  );

  const sessionSelectEl = (
    <div className="px-session-inline">
      <label className="px-label" htmlFor="px-session-select">
        Active Thread
      </label>
      <div className="px-session-inline-row">
        <PixelSelect
          id="px-session-select"
          compact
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
        </PixelSelect>
        <PixelButton
          variant={ButtonVariant.Secondary}
          onClick={() => bridge.newSession()}
        >
          <PixelIcon name={PixelIconName.Plus} />
          <span>New</span>
        </PixelButton>
      </div>
    </div>
  );

  const alertsEl = (
    <>
      {showSignInCard ? (
        <form
          onSubmit={(e) => void handleInlineSignIn(e)}
          className="px-list-item px-alert-surface"
          data-testid="sanctum-inline-login"
          style={{ width: "100%", boxSizing: "border-box", textAlign: "left" }}
        >
          <div className="px-muted">
            Sign in with your password to unlock chat &amp; voice.
          </div>
          {inlineAuthMessage ? (
            <div className="px-muted" style={{ color: "var(--px-bad)" }}>{inlineAuthMessage}</div>
          ) : null}
          <div className="px-composer-row">
            <PixelInput
              type="password"
              aria-label="Operator Password"
              placeholder="Operator password..."
              value={inlinePassword}
              onChange={(e) => setInlinePassword(e.target.value)}
            />
            <PixelButton
              type="submit"
              variant={ButtonVariant.Primary}
              disabled={!inlinePassword || inlineAuthBusy}
            >
              <span>{inlineAuthBusy ? "Signing In..." : "Sign In"}</span>
            </PixelButton>
          </div>
          {onOpenArmory ? (
            <div className="px-row-gap">
              <PixelButton variant={ButtonVariant.Ghost} onClick={onOpenArmory}>
                <span>Open System</span>
              </PixelButton>
            </div>
          ) : null}
        </form>
      ) : !snapshot.connected || !snapshot.runtimeStatus.ready ? (
        <div className="px-row-gap">
          <PixelButton
            variant={ButtonVariant.Secondary}
            disabled={retryingConnection}
            onClick={() => void handleRetryConnection()}
          >
            <PixelIcon name={PixelIconName.Refresh} />
            <span>{retryingConnection ? "Checking..." : "Retry Connection"}</span>
          </PixelButton>
          {onOpenArmory ? (
            <PixelButton variant={ButtonVariant.Ghost} onClick={onOpenArmory}>
              <span>Open System</span>
            </PixelButton>
          ) : null}
        </div>
      ) : null}
      {snapshot.voiceError ? (() => {
        const humanized = humanizeError(snapshot.voiceError);
        return (
          <div
            ref={(el) => { errorBoxRef.current = el; }}
            className="px-list-item px-alert-surface"
            data-testid="sanctum-voice-error"
            role="alert"
            style={{ borderColor: "var(--px-bad)", width: "100%", boxSizing: "border-box", textAlign: "left" }}
          >
            <div className="px-row-between">
              <strong style={{ color: "var(--px-bad)" }}>{humanized.title}</strong>
              <div className="px-row-gap">
                {humanized.retryable ? (
                  <PixelButton
                    variant={ButtonVariant.Primary}
                    onClick={() => {
                      bridge.clearVoiceError?.();
                      void bridge.startVoiceInput();
                    }}
                  >
                    <span>Try Again</span>
                  </PixelButton>
                ) : null}
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => {
                    if (bridge.clearVoiceError) bridge.clearVoiceError();
                    else void bridge.bargeIn();
                  }}
                >
                  <span>Dismiss</span>
                </PixelButton>
              </div>
            </div>
            <div className="px-muted">{humanized.summary}</div>
            {humanized.raw && humanized.raw !== humanized.summary ? (
              <details className="px-muted">
                <summary style={{ cursor: "pointer" }}>Details</summary>
                <div>{humanized.raw}</div>
              </details>
            ) : null}
          </div>
        );
      })() : null}
      {activeSessionGrant && !mobilePaired ? (
        <div
          className="px-list-item px-row-between"
          data-testid="active-session-grant-badge"
        >
          <div className="px-row-gap">
            <PixelBadge tone={BadgeTone.Working}>Session Low-Risk Active</PixelBadge>
            <span className="px-muted">
              {activeSessionGrant.allowed_actions.join(", ")}
              {activeSessionGrant.note_vault_root
                ? ` · ${activeSessionGrant.note_vault_root}`
                : ""}
            </span>
          </div>
          <PixelButton
            variant={ButtonVariant.Ghost}
            disabled={sessionGrantBusy}
            onClick={() => void handleRevokeSessionGrant()}
          >
            <span>{sessionGrantBusy ? "Revoking..." : "Revoke"}</span>
          </PixelButton>
        </div>
      ) : null}
      {sessionGrantError ? (
        <div className="px-muted" role="alert" style={{ color: "var(--px-bad)" }}>
          {sessionGrantError}
        </div>
      ) : null}
      {approvals.length > 0 ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-card" data-testid="pending-approvals-bar">
          <div className="px-row-between">
            <span className="px-label">Pending Approvals ({approvals.length})</span>
            <PixelButton variant={ButtonVariant.Ghost} onClick={() => void loadApprovals()}>
              <PixelIcon name={PixelIconName.Refresh} />
              <span>Refresh</span>
            </PixelButton>
          </div>
          <ul className="px-list">
            {approvals.map((item) => (
              <li key={item.id} className="px-list-item">
                {item.action_approval_card ? (
                  <ActionApprovalCard
                    card={item.action_approval_card}
                    busy={approvalBusyId === item.id}
                    mobileLocked={mobilePaired}
                    errorMessage={approvalErrors[item.id] ?? null}
                    onApprove={(card, options) =>
                      void handleApprovalDecision(card.approval_id, "approve", card.payload_digest, options)
                    }
                    onDiscard={(card) => void handleApprovalDecision(card.approval_id, "deny")}
                  />
                ) : (() => {
                  const isSettingsOnly =
                    item.tool_name === "connector.send"
                    || item.tool_name === "governed_write.execute"
                    || item.tool_name === "browser.forgejo-forms.v1";
                  const lowRiskEligible =
                    !mobilePaired
                    && !isSettingsOnly
                    && isLowRiskGrantActionEligible(item.risk_tier, item.action_kind);
                  const optIn = sessionGrantOptIns[item.id] ?? { remember: false, noteVaultRoot: "" };
                  const missingRequiredVaultRoot =
                    lowRiskEligible
                    && optIn.remember
                    && item.action_kind === LowRiskActionKind.BoundedLocalNoteAppend
                    && optIn.noteVaultRoot.trim().length === 0;
                  return (
                    <>
                      <div className="px-row-between">
                        <strong>{item.tool_name}</strong>
                        <PixelBadge tone={BadgeTone.NeedsYou}>{item.risk_level}</PixelBadge>
                      </div>
                      {item.summary ? <div className="px-muted">{item.summary}</div> : null}
                      {lowRiskEligible && item.action_kind ? (
                        <SessionLowRiskOptIn
                          approvalId={item.id}
                          actionKind={item.action_kind}
                          busy={approvalBusyId === item.id}
                          rememberForSession={optIn.remember}
                          noteVaultRoot={optIn.noteVaultRoot}
                          onToggleRemember={(checked) => updateSessionGrantOptIn(item.id, { remember: checked })}
                          onChangeNoteVaultRoot={(value) => updateSessionGrantOptIn(item.id, { noteVaultRoot: value })}
                        />
                      ) : null}
                      {approvalErrors[item.id] ? (
                        <div className="px-muted" role="alert" style={{ color: "var(--px-bad)" }}>
                          {approvalErrors[item.id]}
                        </div>
                      ) : null}
                      <div className="px-row-gap">
                        {isSettingsOnly ? (
                          <PixelButton
                            variant={ButtonVariant.Primary}
                            onClick={() => {
                              const target =
                                item.tool_name === "browser.forgejo-forms.v1"
                                  ? SettingsSection.Forgejo
                                  : SettingsSection.Connectors;
                              if (bridge.openSettings && !mobilePaired) {
                                bridge.openSettings(target);
                              } else {
                                onOpenArmory?.();
                              }
                            }}
                          >
                            <PixelIcon name={PixelIconName.Settings} />
                            <span>Review in Settings</span>
                          </PixelButton>
                        ) : (
                          <PixelButton
                            variant={ButtonVariant.Primary}
                            disabled={approvalBusyId === item.id || missingRequiredVaultRoot}
                            onClick={() =>
                              void handleApprovalDecision(
                                item.id,
                                "approve",
                                undefined,
                                lowRiskEligible
                                  ? buildLowRiskApproveOptions(item.id, item.action_kind)
                                  : undefined,
                              )
                            }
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
                    </>
                  );
                })()}
              </li>
            ))}
          </ul>
        </PixelFrame>
      ) : null}
    </>
  );

  const chatStreamEl = (
    <div className="px-chat-stream-wrap">
      <PixelFrame variant={FrameVariant.Recessed} className="px-chat-stream" role="log" aria-live="polite">
        <div
          ref={chatStreamRef}
          className="px-chat-stream-inner"
          onScroll={handleChatScroll}
        >
          {snapshot.messages.length === 0 && !showSignInCard ? (
            <div className="px-empty-chat-prompts">
              <div className="px-muted">
                Ready whenever you are — speak or write anytime. Goals, check-ins, and tools flow together in one thread.
              </div>
              <div className="px-row-gap" data-testid="quick-start-prompts">
                {QUICK_START_PROMPTS.map((chip) => {
                  const chipDisabled =
                    !snapshot.connected
                    || !snapshot.runtimeStatus.ready
                    || snapshot.busy
                    || isVoiceActive
                    || isVoiceCapturing
                    || captureBusy;
                  return (
                    <PixelButton
                      key={chip.label}
                      variant={ButtonVariant.Secondary}
                      disabled={chipDisabled}
                      onClick={() => void handleQuickPromptClick(chip.prompt)}
                    >
                      <span>{chip.label}</span>
                    </PixelButton>
                  );
                })}
              </div>
            </div>
          ) : (
            snapshot.messages.map((msg) => {
              if (msg.kind === MessageKind.Tool && msg.toolCard) {
                return (
                  <details key={msg.id} className="px-tool-card" data-testid="tool-stream-card">
                    <summary className="px-tool-card-summary px-label">
                      <span>
                        {humanizeToolName(msg.toolCard.toolName)} — {msg.toolCard.summary}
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
                    <div className="px-muted">Action ID: {msg.toolCard.toolName}</div>
                    {msg.content ? <PixelMarkdown content={msg.content} className="px-msg-body" /> : null}
                  </details>
                );
              }
              if (msg.kind === MessageKind.Proactive) {
                return (
                  <article key={msg.id} className="px-msg px-msg--proactive" data-testid="proactive-card">
                    <header className="px-msg-meta px-label">
                      <PixelBadge tone={BadgeTone.Working}>{msg.category || "Proactive"}</PixelBadge>
                      <span>{new Date(msg.timestamp).toLocaleTimeString()}</span>
                    </header>
                    <PixelMarkdown content={msg.content} className="px-msg-body" />
                  </article>
                );
              }
              if (msg.kind === MessageKind.Clarification) {
                return (
                  <article key={msg.id} className="px-msg px-msg--clarification" data-testid="clarification-card">
                    <header className="px-msg-meta px-label">
                      <PixelBadge tone={BadgeTone.NeedsYou}>Clarification</PixelBadge>
                      <span>{new Date(msg.timestamp).toLocaleTimeString()}</span>
                    </header>
                    <PixelMarkdown content={msg.question || msg.content} className="px-msg-body" />
                    {msg.reason ? <div className="px-muted">{msg.reason}</div> : null}
                    {msg.options && msg.options.length > 0 ? (
                      <div className="px-clarification-options">
                        {msg.options.map((opt) => (
                          <PixelButton
                            key={opt}
                            variant={ButtonVariant.Secondary}
                            disabled={snapshot.busy}
                            onClick={() => void bridge.sendMessage(opt)}
                          >
                            <span>{opt}</span>
                          </PixelButton>
                        ))}
                      </div>
                    ) : null}
                  </article>
                );
              }
              if (msg.kind === MessageKind.Approval && msg.approvalId) {
                if (
                  resolvedApprovalIds.has(msg.approvalId)
                  || approvals.some((item) => item.id === msg.approvalId)
                ) {
                  return null;
                }
                if (msg.actionApprovalCard) {
                  return (
                    <article key={msg.id} className="px-msg px-msg--approval" data-testid="inline-approval-card">
                      <ActionApprovalCard
                        card={msg.actionApprovalCard}
                        busy={approvalBusyId === msg.actionApprovalCard.approval_id}
                        mobileLocked={mobilePaired}
                        errorMessage={approvalErrors[msg.actionApprovalCard.approval_id] ?? null}
                        onApprove={(card, options) =>
                          void handleApprovalDecision(card.approval_id, "approve", card.payload_digest, options)
                        }
                        onDiscard={(card) => void handleApprovalDecision(card.approval_id, "deny")}
                      />
                    </article>
                  );
                }
                const isSettingsOnly =
                  mobilePaired
                  || msg.toolName === "connector.send"
                  || msg.toolName === "governed_write.execute"
                  || msg.toolName === "browser.forgejo-forms.v1";
                const lowRiskEligible =
                  !isSettingsOnly
                  && isLowRiskGrantActionEligible(msg.riskTier, msg.actionKind);
                const optIn = sessionGrantOptIns[msg.approvalId] ?? { remember: false, noteVaultRoot: "" };
                const missingRequiredVaultRoot =
                  lowRiskEligible
                  && optIn.remember
                  && msg.actionKind === LowRiskActionKind.BoundedLocalNoteAppend
                  && optIn.noteVaultRoot.trim().length === 0;
                return (
                  <article key={msg.id} className="px-msg px-msg--approval" data-testid="inline-approval-card">
                    <header className="px-msg-meta px-label">
                      <strong>{msg.toolName || "Approval"}</strong>
                      <PixelBadge tone={BadgeTone.NeedsYou}>{msg.riskLevel || "approval"}</PixelBadge>
                    </header>
                    <PixelMarkdown content={msg.content} className="px-msg-body" />
                    {lowRiskEligible && msg.actionKind ? (
                      <SessionLowRiskOptIn
                        approvalId={msg.approvalId}
                        actionKind={msg.actionKind}
                        busy={approvalBusyId === msg.approvalId}
                        rememberForSession={optIn.remember}
                        noteVaultRoot={optIn.noteVaultRoot}
                        onToggleRemember={(checked) => updateSessionGrantOptIn(msg.approvalId!, { remember: checked })}
                        onChangeNoteVaultRoot={(value) => updateSessionGrantOptIn(msg.approvalId!, { noteVaultRoot: value })}
                      />
                    ) : null}
                    {approvalErrors[msg.approvalId] ? (
                      <div className="px-muted" role="alert" style={{ color: "var(--px-bad)" }}>
                        {approvalErrors[msg.approvalId]}
                      </div>
                    ) : null}
                    <div className="px-row-gap">
                      {isSettingsOnly ? (
                        <PixelButton
                          variant={ButtonVariant.Primary}
                          onClick={() => {
                            if (bridge.openSettings && !mobilePaired) {
                              bridge.openSettings(
                                msg.toolName === "browser.forgejo-forms.v1"
                                  ? SettingsSection.Forgejo
                                  : SettingsSection.Connectors,
                              );
                            } else {
                              onOpenArmory?.();
                            }
                          }}
                        >
                          <PixelIcon name={PixelIconName.Settings} />
                          <span>Review in Settings</span>
                        </PixelButton>
                      ) : (
                        <PixelButton
                          variant={ButtonVariant.Primary}
                          disabled={approvalBusyId === msg.approvalId || missingRequiredVaultRoot}
                          onClick={() =>
                            void handleApprovalDecision(
                              msg.approvalId!,
                              "approve",
                              undefined,
                              lowRiskEligible
                                ? buildLowRiskApproveOptions(msg.approvalId!, msg.actionKind)
                                : undefined,
                            )
                          }
                        >
                          <PixelIcon name={PixelIconName.Check} />
                          <span>Approve</span>
                        </PixelButton>
                      )}
                      {!mobilePaired ? (
                        <PixelButton
                          variant={ButtonVariant.Danger}
                          disabled={approvalBusyId === msg.approvalId}
                          onClick={() => void handleApprovalDecision(msg.approvalId!, "deny")}
                        >
                          <PixelIcon name={PixelIconName.Close} />
                          <span>Deny</span>
                        </PixelButton>
                      ) : null}
                    </div>
                  </article>
                );
              }
              const msgClass =
                msg.kind === MessageKind.User
                  ? "px-msg px-msg--user"
                  : msg.kind === MessageKind.Error
                    ? "px-msg px-msg--error"
                    : "px-msg px-msg--agent";
              const isEditingThis =
                msg.kind === MessageKind.User
                && editingMsgId === msg.id
                && !snapshot.busy
                && !isVoiceActive;
              return (
                <article key={msg.id} className={msgClass}>
                  <header className="px-msg-meta px-label">
                    <span>{msg.kind === MessageKind.User ? "Operator" : msg.kind === MessageKind.Error ? "Blocked" : "Seraph"}</span>
                    <div className="px-row-gap">
                      {msg.kind === MessageKind.Agent && msg.verificationState ? (
                        <span data-testid="stream-verification-badge">
                          {renderVerificationBadge(msg.verificationState)}
                        </span>
                      ) : null}
                      {msg.kind === MessageKind.User && !snapshot.busy && !isVoiceActive && !isEditingThis ? (
                        <PixelButton
                          variant={ButtonVariant.Ghost}
                          aria-label="Edit message"
                          onClick={() => {
                            setEditingMsgId(msg.id);
                            setEditingDraft(msg.content);
                          }}
                        >
                          <span>Edit</span>
                        </PixelButton>
                      ) : null}
                      <span>{new Date(msg.timestamp).toLocaleTimeString()}</span>
                    </div>
                  </header>
                  {isEditingThis ? (
                    <form
                      className="px-msg-edit-row"
                      onSubmit={(e) => {
                        e.preventDefault();
                        const trimmed = editingDraft.trim();
                        if (!trimmed) return;
                        setEditingMsgId(null);
                        setEditingDraft("");
                        void bridge.sendMessage(trimmed);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Escape") {
                          e.stopPropagation();
                          setEditingMsgId(null);
                          setEditingDraft("");
                        }
                      }}
                    >
                      <input
                        type="text"
                        className="px-input"
                        aria-label="Edit user message"
                        value={editingDraft}
                        onChange={(e) => setEditingDraft(e.target.value)}
                      />
                      <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={!editingDraft.trim()}>
                        <span>Send</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        onClick={() => {
                          setEditingMsgId(null);
                          setEditingDraft("");
                        }}
                      >
                        <span>Cancel</span>
                      </PixelButton>
                    </form>
                  ) : msg.kind === MessageKind.Agent && msg.verificationState === StreamVerificationState.ReceiptFailed ? (
                    <div className="px-muted" role="alert" data-testid="retracted-stream-message">
                      This streamed response failed receipt verification and was retracted.
                    </div>
                  ) : (
                    <PixelMarkdown content={msg.content} className="px-msg-body" />
                  )}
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
        </div>
      </PixelFrame>
      {showJumpLatest ? (
        <button
          type="button"
          className="px-btn px-btn--secondary px-jump-latest-btn"
          data-testid="jump-latest-btn"
          aria-label="Jump to latest message"
          onClick={() => scrollChatToBottom(true)}
        >
          <span>↓ Latest</span>
        </button>
      ) : null}
    </div>
  );

  const attachmentsEl = (
    <>
        {snapshot.ttsWarning ? (
          <div className="px-tts-banner" data-testid="sanctum-tts-warning" role="status">
            <span>{snapshot.ttsWarning}</span>
            <PixelButton variant={ButtonVariant.Ghost} onClick={() => bridge.clearTtsWarning?.()}>
              <span>Dismiss</span>
            </PixelButton>
          </div>
        ) : null}

        {capturePreview ? (
          <PixelFrame className="px-card" data-testid="capture-preview-sheet">
            <div className="px-row-between">
              <strong className="px-label">
                Capture Preview: {capturePreview.app_name}
                {capturePreview.window_title ? ` — ${capturePreview.window_title}` : ""}
              </strong>
              <span className="px-muted">{(capturePreview.byte_len / 1024).toFixed(1)} KB</span>
            </div>
            <img
              src={capturePreview.data_url}
              alt="Captured screen region"
              style={{ maxWidth: "100%", maxHeight: "180px", objectFit: "contain" }}
            />
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={captureBusy || !bridge.confirmCaptureUpload}
                onClick={() => void handleConfirmCaptureUpload()}
              >
                <span>{captureBusy ? "Uploading..." : "Upload"}</span>
              </PixelButton>
              <PixelButton
                variant={ButtonVariant.Ghost}
                disabled={captureBusy}
                onClick={() => void handleDiscardCapture()}
              >
                <span>Discard</span>
              </PixelButton>
            </div>
          </PixelFrame>
        ) : null}

        {offlineDrafts.length > 0 ? (
          <PixelFrame className="px-card" data-testid="offline-drafts-panel">
            <div className="px-row-between">
              <strong className="px-label">Offline Drafts ({offlineDrafts.length})</strong>
              <span className="px-muted">Never auto-sent — tap to send.</span>
            </div>
            <ul className="px-list">
              {offlineDrafts.map((item) => (
                <li key={item.client_msg_id} className="px-list-item">
                  <div className="px-row-between">
                    <span>{item.text}</span>
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={draftBusyId === item.client_msg_id || !bridge.replayOfflineDraft}
                        onClick={() => void handleReplayDraft(item.client_msg_id)}
                      >
                        <span>Send Now</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        disabled={draftBusyId === item.client_msg_id || !bridge.discardOfflineDraft}
                        onClick={() => void handleDiscardDraft(item.client_msg_id)}
                      >
                        <span>Discard</span>
                      </PixelButton>
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          </PixelFrame>
        ) : null}

        <PixelFrame className="px-composer">
          {snapshot.partialTranscript ? (
            <div className="px-muted" data-testid="voice-partial-transcript">
              Hearing: {snapshot.partialTranscript}
            </div>
          ) : isVoiceCapturing && snapshot.connected && !showSignInCard ? (
            <div className="px-muted" data-testid="voice-listening-cue">
              Listening… speak now, then press Send Voice or release your talk key.
            </div>
          ) : null}
          {actionError ? (
            <div className="px-muted" role="alert">
              {actionError}
            </div>
          ) : null}
          <form onSubmit={(e) => void handleSubmit(e)} className="px-composer-row">
            {isVoiceCapturing ? (
              <>
                <PixelButton
                  variant={ButtonVariant.Primary}
                  aria-label="Send Voice"
                  onClick={() => void handleSendVoiceClick()}
                >
                  <PixelIcon name={PixelIconName.Send} />
                  <span>Send Voice</span>
                </PixelButton>
                <PixelButton
                  variant={ButtonVariant.Danger}
                  aria-label="Cancel Voice"
                  onClick={() => void handleStopOrCancel()}
                >
                  <PixelIcon name={PixelIconName.Close} />
                  <span>Cancel</span>
                </PixelButton>
              </>
            ) : (
              <>
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  aria-label="Speak"
                  onClick={() => void handleSpeakClick()}
                >
                  <PixelIcon name={PixelIconName.Mic} />
                  <span>Speak</span>
                </PixelButton>
                {isVoiceActive || snapshot.busy ? (
                  <PixelButton
                    variant={ButtonVariant.Danger}
                    aria-label="Stop"
                    onClick={() => void handleStopOrCancel()}
                  >
                    <PixelIcon name={PixelIconName.Stop} />
                    <span>{snapshot.voiceState === CompanionState.Speaking ? "Stop Audio" : "Stop"}</span>
                  </PixelButton>
                ) : null}
              </>
            )}
            <PixelButton
              variant={ButtonVariant.Ghost}
              aria-label={snapshot.speakEnabled ? "Mute Speech Output" : "Enable Speech Output"}
              aria-pressed={snapshot.speakEnabled}
              onClick={() => void bridge.setSpeakEnabled(!snapshot.speakEnabled)}
            >
              <PixelIcon name={snapshot.speakEnabled ? PixelIconName.Speaker : PixelIconName.SpeakerOff} />
              <span>{snapshot.speakEnabled ? "Speak: ON" : "Speak: OFF"}</span>
            </PixelButton>
            {bridge.captureRegionPreview && !mobilePaired ? (
              <PixelButton
                variant={ButtonVariant.Ghost}
                aria-label="Capture Region"
                disabled={captureBusy}
                onClick={() => void handleCaptureRegion()}
              >
                <PixelIcon name={PixelIconName.Spark} />
                <span>Capture</span>
              </PixelButton>
            ) : null}
            <PixelInput
              ref={composerInputRef}
              type="text"
              aria-label="Message Seraph"
              placeholder="Ask Seraph or press Speak..."
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
            />
            {bridge.enqueueOfflineDraft && draft.trim() && (!snapshot.connected || snapshot.voiceError) ? (
              <PixelButton
                variant={ButtonVariant.Secondary}
                aria-label="Save Offline Draft"
                onClick={() => void handleSaveOfflineDraft()}
              >
                <span>Save Draft</span>
              </PixelButton>
            ) : null}
            {supportsVoiceSettings ? (
              <button
                type="button"
                className={`px-btn px-btn--ghost px-voice-tray-toggle${voiceTrayOpen ? " px-voice-tray-toggle--open" : ""}`}
                data-testid="voice-tray-toggle"
                aria-expanded={voiceTrayOpen}
                aria-label="Voice controls"
                title="Voice, speed, language & sample"
                onClick={() => setVoiceTrayOpen((open) => !open)}
              >
                <PixelIcon name={snapshot.speakEnabled ? PixelIconName.Speaker : PixelIconName.SpeakerOff} />
                <span>Voice</span>
                {voiceMismatchWarning ? (
                  <span className="px-voice-warning-dot" data-testid="voice-warning-dot" aria-label="Language mismatch warning" />
                ) : null}
              </button>
            ) : null}
            <PixelButton
              type="submit"
              variant={ButtonVariant.Primary}
              disabled={!draft.trim() || snapshot.busy}
            >
              <PixelIcon name={PixelIconName.Send} />
              <span>Send</span>
            </PixelButton>
          </form>
          {supportsVoiceSettings && voiceTrayOpen ? (
            <div className="px-voice-tray" data-testid="voice-settings-tray">
              <div className="px-voice-settings-row" data-testid="voice-settings-row">
                <label className="px-voice-setting">
                  <span className="px-label">Voice</span>
                  <PixelSelect
                    compact
                    aria-label="Voice"
                    value={selectedTtsVoice}
                    onChange={(e) => void applyVoiceSettings({ ttsVoice: e.target.value })}
                  >
                    {voiceOptions.map((voiceId) => (
                      <option key={voiceId} value={voiceId}>
                        {formatVoiceOptionLabel(describeVoiceItem(voiceId, voiceMetadata))}
                      </option>
                    ))}
                  </PixelSelect>
                </label>
                <label className="px-voice-setting">
                  <span className="px-label">Speed</span>
                  <PixelSelect
                    compact
                    aria-label="Voice Speed"
                    value={String(selectedTtsSpeed)}
                    onChange={(e) => {
                      const parsed = Number.parseFloat(e.target.value);
                      if (Number.isFinite(parsed)) {
                        void applyVoiceSettings({ ttsSpeed: parsed });
                      }
                    }}
                  >
                    {!TTS_SPEED_OPTIONS.some((opt) => opt.value === selectedTtsSpeed) ? (
                      <option value={String(selectedTtsSpeed)}>{selectedTtsSpeed.toFixed(2)}×</option>
                    ) : null}
                    {TTS_SPEED_OPTIONS.map((opt) => (
                      <option key={opt.value} value={String(opt.value)}>
                        {opt.label}
                      </option>
                    ))}
                  </PixelSelect>
                </label>
                <label className="px-voice-setting">
                  <span className="px-label">Lang</span>
                  <PixelSelect
                    compact
                    aria-label="Voice Language"
                    value={selectedVoiceLanguage}
                    onChange={(e) => void applyVoiceSettings({ voiceLanguage: e.target.value })}
                  >
                    {!VOICE_LANGUAGE_OPTIONS.some((opt) => opt.value === selectedVoiceLanguage) ? (
                      <option value={selectedVoiceLanguage}>{selectedVoiceLanguage.toUpperCase()}</option>
                    ) : null}
                    {VOICE_LANGUAGE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </PixelSelect>
                </label>
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  aria-label="Hear sample"
                  disabled={!voiceSidecarReady || sampleBusy}
                  onClick={() => void handleHearVoiceSample()}
                >
                  <PixelIcon name={PixelIconName.Speaker} />
                  <span>{sampleBusy ? "Playing..." : "Hear sample"}</span>
                </PixelButton>
              </div>
              {voiceMismatchWarning ? (
                <div className="px-muted" data-testid="voice-language-mismatch" role="status">
                  {voiceMismatchWarning}
                </div>
              ) : null}
            </div>
          ) : null}
        </PixelFrame>
    </>
  );

  const latestReply = (() => {
    for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
      const m = snapshot.messages[i];
      if (
        m.kind === MessageKind.Agent
        || m.kind === MessageKind.Proactive
        || m.kind === MessageKind.Clarification
        || m.kind === MessageKind.Error
      ) {
        return m;
      }
    }
    return null;
  })();

  if (overlayMode === CockpitOverlayMode.Zen) {
    const hasZenAlerts =
      showSignInCard
      || !snapshot.connected
      || !snapshot.runtimeStatus.ready
      || Boolean(snapshot.voiceError)
      || approvals.length > 0
      || Boolean(activeSessionGrant && !mobilePaired);
    const isErrorTeaser = !isVoiceActive && latestReply?.kind === MessageKind.Error;
    return (
      <div className="px-sanctum-zen" data-testid="sanctum-view" data-overlay-mode={overlayMode}>
        <div className="px-zen-dock">
          {hasZenAlerts ? (
            <PixelFrame variant={FrameVariant.Gold} className="px-card px-zen-alerts">
              {statusBadgeEl}
              {alertsEl}
            </PixelFrame>
          ) : null}
          {latestReply || isVoiceActive ? (
            <PixelFrame
              variant={isErrorTeaser ? FrameVariant.Alert : FrameVariant.Primary}
              className="px-zen-teaser"
            >
              <div className="px-zen-teaser-body">
                {!hasZenAlerts ? statusBadgeEl : null}
                <span className="px-zen-teaser-text">
                  {isVoiceActive
                    ? snapshot.partialTranscript || COMPANION_STATE_LABELS[effectiveCompanionState]
                    : stripInlineMarkdown(latestReply?.question || latestReply?.content || "").replace(/\s+/g, " ").trim()}
                </span>
              </div>
              <div className="px-row-gap">
                {isErrorTeaser && latestReply?.settingsSection && bridge.openSettings ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() => bridge.openSettings?.(latestReply.settingsSection)}
                  >
                    <PixelIcon name={PixelIconName.Settings} />
                    <span>Open Settings</span>
                  </PixelButton>
                ) : null}
                {onRequestOverlayMode ? (
                  <PixelButton
                    variant={ButtonVariant.Ghost}
                    onClick={() => onRequestOverlayMode(CockpitOverlayMode.Companion)}
                  >
                    <span>Open Chat</span>
                  </PixelButton>
                ) : null}
              </div>
            </PixelFrame>
          ) : null}
          {attachmentsEl}
        </div>
      </div>
    );
  }

  if (overlayMode === CockpitOverlayMode.Companion) {
    const dockTone =
      effectiveCompanionState === CompanionState.Alert
      || !snapshot.connected
      || (!snapshot.runtimeStatus.ready && effectiveCompanionState === CompanionState.Idle)
        ? "alert"
        : isVoiceActive || snapshot.busy
          ? "working"
          : "ready";
    return (
      <div className="px-sanctum-companion" data-testid="sanctum-view" data-overlay-mode={overlayMode}>
        <DockablePanel
          ariaLabel="Seraph Chat"
          collapsedLabel="Seraph · Chat"
          statusTone={dockTone}
          headerLeading={
            <div className="px-row-gap">
              <span className="px-title">Seraph</span>
              {statusBadgeEl}
            </div>
          }
        >
          {!showSignInCard ? (
            <PixelFrame variant={FrameVariant.Gold} className="px-companion-header">
              <div className="px-row-between">
                {snapshot.runtimeStatus.detail ? (
                  <span className="px-muted px-companion-detail">{snapshot.runtimeStatus.detail}</span>
                ) : <span />}
              </div>
              {sessionSelectEl}
            </PixelFrame>
          ) : null}
          {alertsEl}
          {!showSignInCard ? chatStreamEl : null}
          {!showSignInCard ? attachmentsEl : null}
        </DockablePanel>
      </div>
    );
  }

  return (
    <div className="px-sanctum-grid px-sanctum-deepwork" data-testid="sanctum-view" data-overlay-mode={overlayMode}>
      <aside className="px-sidebar-stack">
        <PixelFrame variant={FrameVariant.Gold} className="px-companion-plaque">
          <div className="px-title">Seraph</div>
          {statusBadgeEl}
          {snapshot.runtimeStatus.detail ? (
            <div className="px-muted">{snapshot.runtimeStatus.detail}</div>
          ) : null}
        </PixelFrame>
        <PixelFrame className="px-card">
          {sessionSelectEl}
        </PixelFrame>
      </aside>
      <section className="px-chat-column">
        {alertsEl}
        {chatStreamEl}
        {attachmentsEl}
      </section>
    </div>
  );
}
