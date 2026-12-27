import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  HostPlatform,
  PermissionState,
  PixelIconName,
  SettingsSection,
  SystemSettingsPane,
  type EdgeRuntimeStatus,
  type VoiceMetadataItem,
} from "../types";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import { QrCodeSvg, encodePairingUrl } from "../lib/qrSvg";
import { humanizeReadinessReason } from "../lib/humanErrors";
import { describeVoiceItem, samplePhraseForLanguage } from "../lib/voiceCatalog";
import { LocalModelPackCard } from "./LocalModelPackCard";
import { ModelConfigSection } from "./ModelConfigSection";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface SetupWizardModalProps {
  bridge: SeraphHostBridge;
  snapshot: ChatSnapshot;
  edgeStatus: EdgeRuntimeStatus | null;
  open: boolean;
  onClose: () => void;
  onCompleted?: (nextStatus: EdgeRuntimeStatus | null) => void;
  onOpenModelSettings?: () => void;
  onOpenArmory?: () => void;
}

const TAILNET_ORIGIN_RE =
  /^https:\/\/[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+\.ts\.net$/i;

const STEP_TITLES = [
  "Connect Host",
  "Connect AI",
  "Voice & Shortcut",
  "Pair iPhone (Optional)",
] as const;

function permissionLabel(state?: string): string {
  switch (state) {
    case PermissionState.Granted:
      return "Allowed";
    case PermissionState.Denied:
      return "Blocked in System Settings";
    case PermissionState.Restricted:
      return "Restricted";
    case PermissionState.Unsupported:
      return "Not required on this device";
    default:
      return "Not requested yet";
  }
}

export function SetupWizardModal({
  bridge,
  snapshot,
  edgeStatus,
  open,
  onClose,
  onCompleted,
  onOpenModelSettings,
  onOpenArmory,
}: SetupWizardModalProps) {
  const [step, setStep] = useState(0);
  const [hostDraft, setHostDraft] = useState(edgeStatus?.backendOrigin ?? "");
  const [password, setPassword] = useState("");
  const [showReauthForm, setShowReauthForm] = useState(false);
  const [stepBusy, setStepBusy] = useState(false);
  const [stepMessage, setStepMessage] = useState<string | null>(null);
  const [stepError, setStepError] = useState<string | null>(null);

  const [aiSummary, setAiSummary] = useState<{ ready: boolean; label: string; detail: string } | null>(null);
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(() =>
    bridge.getMobilePairingStatus ? null : false,
  );
  const [voiceAvailable, setVoiceAvailable] = useState(false);
  const [voiceMetadata, setVoiceMetadata] = useState<VoiceMetadataItem[]>([]);
  const [sampleBusy, setSampleBusy] = useState(false);

  const [pairCode, setPairCode] = useState<{
    origin: string;
    pairing_id: string;
    credential: string;
  } | null>(null);
  const sampleAudioRef = useRef<HTMLAudioElement | null>(null);
  const sampleUrlRef = useRef<string | null>(null);
  const pairGenRef = useRef(0);
  const pairAbortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const openRef = useRef(open);
  openRef.current = open;
  const handleCloseRef = useRef<() => void>(() => {});

  const invalidatePairingSecret = () => {
    const hadPending = pairAbortRef.current !== null;
    pairGenRef.current += 1;
    pairAbortRef.current?.abort();
    pairAbortRef.current = null;
    if (hadPending && mountedRef.current) {
      setStepBusy(false);
    }
    setPairCode(null);
  };

  const cleanupSampleAudio = () => {
    if (sampleAudioRef.current) {
      sampleAudioRef.current.pause();
      sampleAudioRef.current = null;
    }
    if (sampleUrlRef.current) {
      URL.revokeObjectURL(sampleUrlRef.current);
      sampleUrlRef.current = null;
    }
  };

  useEffect(() => {
    setHostDraft(edgeStatus?.backendOrigin ?? "");
  }, [edgeStatus?.backendOrigin]);

  useEffect(() => {
    if (!open) {
      invalidatePairingSecret();
      cleanupSampleAudio();
      return;
    }
    setShowReauthForm(false);
    setStepMessage(null);
    setStepError(null);
    const clearCode = () => invalidatePairingSecret();
    window.addEventListener("blur", clearCode);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        invalidatePairingSecret();
        handleCloseRef.current();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("blur", clearCode);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open, onClose]);

  useEffect(() => {
    if (step !== 3) {
      invalidatePairingSecret();
    }
  }, [step]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      pairGenRef.current += 1;
      pairAbortRef.current?.abort();
      pairAbortRef.current = null;
      cleanupSampleAudio();
    };
  }, []);

  useEffect(() => {
    setMobileLocked(bridge.getMobilePairingStatus ? null : false);
  }, [bridge]);

  useEffect(() => {
    if (!open || step !== 1) {
      setMobileLocked(bridge.getMobilePairingStatus ? null : false);
      return;
    }
    setMobileLocked(bridge.getMobilePairingStatus ? null : false);
    let cancelled = false;
    void (async () => {
      const paired = await isMobilePairingActive(bridge);
      if (!cancelled) setMobileLocked(paired);
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, open, step]);

  useEffect(() => {
    if (!open || step !== 1) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/runtime/status", { cache: "no-store" });
        if (!resp.ok || cancelled) return;
        const data = (await resp.json()) as {
          effective_runtime?: {
            inference_ready?: boolean;
            model_label?: string;
            model?: string;
            inference_readiness?: { status?: string; reasons?: string[] };
          };
        };
        if (cancelled) return;
        const eff = data.effective_runtime;
        const ready = eff?.inference_ready === true && eff?.inference_readiness?.status === "ready";
        setAiSummary({
          ready,
          label: ready
            ? eff?.model_label || eff?.model || "AI Route Ready"
            : "AI Route Not Ready Yet",
          detail: ready
            ? "Your active inference slot is configured."
            : eff?.inference_readiness?.reasons?.[0]
              ? humanizeReadinessReason(eff.inference_readiness.reasons[0])
              : "Choose Private Cloud (NEAR AI) or My Own Server in Model Settings.",
        });
      } catch {
        if (!cancelled) {
          setAiSummary({
            ready: false,
            label: "Could not inspect AI route",
            detail: "Connect and sign in on Step 1, or configure later in Model Settings.",
          });
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, open, step]);

  useEffect(() => {
    if (!open || step !== 2) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/voice/status", { cache: "no-store" });
        if (!resp.ok || cancelled) {
          if (!cancelled) setVoiceAvailable(false);
          return;
        }
        const data = (await resp.json().catch(() => null)) as {
          available?: boolean;
          voice_metadata?: VoiceMetadataItem[];
        } | null;
        if (cancelled) return;
        if (!data) {
          setVoiceAvailable(false);
          return;
        }
        setVoiceAvailable(data.available === true);
        if (Array.isArray(data.voice_metadata)) {
          setVoiceMetadata(data.voice_metadata);
        }
      } catch {
        if (!cancelled) setVoiceAvailable(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, open, step]);

  if (!open) return null;

  const markSetupDone = async (closeOnError = false) => {
    invalidatePairingSecret();
    let updated: EdgeRuntimeStatus | null = null;
    if (bridge.updateHudConfig) {
      try {
        updated = await bridge.updateHudConfig({ setupCompleted: true });
      } catch (err) {
        if (closeOnError) {
          onClose();
          return;
        }
        setStepError(
          err instanceof Error
            ? `Could not save setup state: ${err.message}`
            : "Could not save setup completion state.",
        );
        return;
      }
    }
    onCompleted?.(updated);
    onClose();
  };

  const handleSaveHost = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = hostDraft.trim();
    if (!bridge.updateHudConfig || !trimmed) return;
    setStepBusy(true);
    setStepError(null);
    setStepMessage(null);
    try {
      await bridge.updateHudConfig({ backendOrigin: trimmed });
      await bridge.refreshRuntimeStatus();
      setStepMessage(`Saved host: ${trimmed}`);
    } catch (err) {
      setStepError(err instanceof Error ? err.message : "Could not save host address.");
    } finally {
      setStepBusy(false);
    }
  };

  const handleSignIn = async (event: FormEvent) => {
    event.preventDefault();
    if (!bridge.desktopLogin || !password) return;
    setStepBusy(true);
    setStepError(null);
    setStepMessage(null);
    try {
      const ok = await bridge.desktopLogin(password);
      setPassword("");
      if (ok) {
        await bridge.refreshRuntimeStatus();
        setStepMessage("Signed in to Seraph.");
      } else {
        setStepError("That Seraph password was not accepted.");
      }
    } catch {
      setStepError("Could not reach your Seraph host to sign in.");
    } finally {
      setStepBusy(false);
    }
  };

  const handleHearSample = async () => {
    if (!voiceAvailable || sampleBusy) return;
    setSampleBusy(true);
    setStepError(null);
    const voice = snapshot.ttsVoice || "af_heart";
    const speed = typeof snapshot.ttsSpeed === "number" ? snapshot.ttsSpeed : 1.0;
    const rawLang = snapshot.voiceLanguage || "auto";
    const lang = rawLang === "auto" ? describeVoiceItem(voice, voiceMetadata).primary_locale : rawLang;
    const text = samplePhraseForLanguage(lang);
    try {
      if (bridge.previewVoiceSample) {
        await bridge.previewVoiceSample({ text, voice, speed, language: rawLang === "auto" ? undefined : rawLang });
      } else {
        const resp = await bridge.apiFetch("/api/voice/tts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            text,
            voice,
            speed,
            ...(rawLang !== "auto" ? { language: rawLang } : {}),
          }),
        });
        if (!resp.ok) {
          throw new Error(`Sample unavailable (HTTP ${resp.status}).`);
        }
        const blob = await resp.blob();
        if (!mountedRef.current || !openRef.current) return;
        cleanupSampleAudio();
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
        } catch (playErr) {
          cleanup();
          throw playErr;
        }
      }
    } catch (err) {
      setStepError(err instanceof Error ? err.message : "Could not play voice sample.");
    } finally {
      setSampleBusy(false);
    }
  };

  const candidateOrigin = (
    edgeStatus?.backendOrigin
    || (typeof window !== "undefined" ? window.location.origin : "")
  ).replace(/\/+$/, "");
  const canGeneratePairing = TAILNET_ORIGIN_RE.test(candidateOrigin);

  const handleGeneratePairingQr = async () => {
    invalidatePairingSecret();
    const gen = pairGenRef.current;
    const controller = new AbortController();
    pairAbortRef.current = controller;
    setStepBusy(true);
    setStepError(null);
    try {
      const resp = await bridge.apiFetch("/api/nodes/pairings/coach-phone", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: "iPhone" }),
        signal: controller.signal,
      });
      if (gen !== pairGenRef.current || !openRef.current || !mountedRef.current) return;
      if (!resp.ok) {
        setStepError(`Could not create iPhone pairing code (HTTP ${resp.status}).`);
        return;
      }
      const created = (await resp.json()) as {
        pairing_id?: string;
        credential?: string;
      };
      if (gen !== pairGenRef.current || !openRef.current || !mountedRef.current) return;
      if (!created.pairing_id || !created.credential) {
        setStepError("Server returned an incomplete pairing code.");
        return;
      }
      setPairCode({
        origin: candidateOrigin,
        pairing_id: created.pairing_id,
        credential: created.credential,
      });
    } catch {
      if (gen === pairGenRef.current && openRef.current && mountedRef.current) {
        setStepError("Could not reach your Seraph host to create a pairing QR.");
      }
    } finally {
      if (pairAbortRef.current === controller) {
        pairAbortRef.current = null;
        if (mountedRef.current) setStepBusy(false);
      }
    }
  };

  const handleOpenModel = () => {
    if (onOpenModelSettings) {
      onOpenModelSettings();
    } else {
      bridge.openSettings?.(SettingsSection.Model);
    }
  };

  const isDesktop =
    bridge.platform === HostPlatform.TauriMacos || bridge.platform === HostPlatform.TauriLinux;
  const alreadySignedIn = snapshot.connected || edgeStatus?.hasOperatorSession === true;

  const handleClose = () => {
    if (alreadySignedIn && edgeStatus?.setupCompleted === false && bridge.updateHudConfig) {
      void markSetupDone(true);
      return;
    }
    onClose();
  };
  handleCloseRef.current = handleClose;

  return (
    <div
      className="px-drawer-backdrop"
      data-testid="setup-wizard-backdrop"
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          handleClose();
        }
      }}
    >
      <PixelFrame
        variant={FrameVariant.Gold}
        className="px-drawer-panel"
        role="dialog"
        aria-modal="true"
        aria-label="Seraph Setup Wizard"
        data-testid="setup-wizard-modal"
      >
        <div className="px-drawer-header">
          <div className="px-row-between">
            <h2 className="px-title">Welcome to Seraph — Step {step + 1} of 4: {STEP_TITLES[step]}</h2>
            <PixelButton variant={ButtonVariant.Ghost} onClick={handleClose}>
              <PixelIcon name={PixelIconName.Close} />
              <span>Close</span>
            </PixelButton>
          </div>
          <div className="px-row-gap">
            {STEP_TITLES.map((title, idx) => (
              <PixelButton
                key={title}
                variant={idx === step ? ButtonVariant.Primary : ButtonVariant.Ghost}
                onClick={() => {
                  setStepMessage(null);
                  setStepError(null);
                  setStep(idx);
                }}
              >
                <span>{idx + 1}. {title}</span>
              </PixelButton>
            ))}
          </div>
        </div>

        <div className="px-drawer-body">
          {stepMessage ? <div className="px-muted">{stepMessage}</div> : null}
          {stepError ? (
            <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
              <div className="px-muted" role="alert">{stepError}</div>
            </PixelFrame>
          ) : null}

          {step === 0 ? (
            <div className="px-sidebar-stack" data-testid="wizard-step-host">
              <div className="px-row-between">
                <span className="px-label">Connection Status</span>
                <PixelBadge tone={snapshot.connected ? BadgeTone.Ready : BadgeTone.NeedsYou}>
                  {snapshot.connected ? "Connected" : snapshot.runtimeStatus.label}
                </PixelBadge>
              </div>
              {bridge.updateHudConfig ? (
                <form onSubmit={(e) => void handleSaveHost(e)} className="px-composer-row">
                  <input
                    type="url"
                    className="px-input"
                    aria-label="Seraph Host Address"
                    placeholder="https://your-seraph-host.ts.net"
                    value={hostDraft}
                    onChange={(e) => setHostDraft(e.target.value)}
                  />
                  <PixelButton type="submit" variant={ButtonVariant.Secondary} disabled={stepBusy || !hostDraft.trim()}>
                    <span>Save Host</span>
                  </PixelButton>
                </form>
              ) : null}
              {bridge.desktopLogin ? (
                alreadySignedIn && !showReauthForm ? (
                  <PixelFrame className="px-editor-card" data-testid="wizard-already-signed-in">
                    <div className="px-row-between">
                      <span className="px-muted">
                        Signed in to <strong>{candidateOrigin || "Seraph"}</strong>.
                      </span>
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        onClick={() => setShowReauthForm(true)}
                      >
                        <span>Sign in with a different password</span>
                      </PixelButton>
                    </div>
                  </PixelFrame>
                ) : (
                  <form onSubmit={(e) => void handleSignIn(e)} className="px-composer-row">
                    <input
                      type="password"
                      className="px-input"
                      aria-label="Your Seraph password"
                      placeholder="Your Seraph password..."
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                    />
                    <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={stepBusy || !password}>
                      <span>Sign In</span>
                    </PixelButton>
                  </form>
                )
              ) : (
                <div className="px-muted">
                  Already connected through this browser session.
                </div>
              )}
            </div>
          ) : null}

          {step === 1 ? (
            <div className="px-sidebar-stack" data-testid="wizard-step-ai">
              <div className="px-row-between">
                <span className="px-label">Active AI Route</span>
                <PixelBadge tone={aiSummary?.ready ? BadgeTone.Ready : BadgeTone.NeedsYou}>
                  {aiSummary?.label ?? "Checking..."}
                </PixelBadge>
              </div>
              {aiSummary?.detail ? <div className="px-muted">{aiSummary.detail}</div> : null}
              <div className="px-editor-grid">
                <PixelFrame className="px-editor-card">
                  <strong>Private Cloud (NEAR AI)</strong>
                  <div className="px-muted">
                    Use a TEE-hosted model from Seraph&apos;s approved slot allowlist. No silent fallback between providers.
                  </div>
                </PixelFrame>
                <PixelFrame className="px-editor-card">
                  <strong>My Own Server</strong>
                  <div className="px-muted">
                    Point a slot at your own OpenAI-compatible server on loopback, LAN, or Tailscale.
                  </div>
                </PixelFrame>
              </div>
              <ModelConfigSection
                bridge={bridge}
                mobileLocked={mobileLocked}
                onUpdated={() => {
                  void bridge.refreshRuntimeStatus();
                }}
              />
              <div className="px-row-gap">
                <PixelButton variant={ButtonVariant.Secondary} onClick={handleOpenModel}>
                  <PixelIcon name={PixelIconName.Settings} />
                  <span>Open Model Settings</span>
                </PixelButton>
              </div>
              <div className="px-muted">
                Setup makes zero live inference calls — you test chat whenever you&apos;re ready.
              </div>
              <details>
                <summary className="px-label" style={{ cursor: "pointer" }}>
                  Advanced: Local offline packs (awaiting reviewed SHA-256 manifest pins)
                </summary>
                <div style={{ marginTop: "0.75rem" }}>
                  <LocalModelPackCard bridge={bridge} mobileLocked={mobileLocked} />
                </div>
              </details>
            </div>
          ) : null}

          {step === 2 ? (
            <div className="px-sidebar-stack" data-testid="wizard-step-voice">
              <div className="px-editor-grid">
                <div className="px-list-item">
                  <div className="px-label">Microphone</div>
                  <div className="px-muted">{permissionLabel(edgeStatus?.micPermission)}</div>
                </div>
                <div className="px-list-item">
                  <div className="px-label">Speech Recognition</div>
                  <div className="px-muted">{permissionLabel(edgeStatus?.speechPermission)}</div>
                </div>
                <div className="px-list-item">
                  <div className="px-label">Talk Shortcut</div>
                  <div className="px-muted">{edgeStatus?.hotkey ?? "Option+Space"}</div>
                </div>
              </div>
              {edgeStatus?.hotkeyError ? (
                <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
                  <div className="px-muted">{edgeStatus.hotkeyError}</div>
                  {onOpenArmory ? (
                    <PixelButton variant={ButtonVariant.Secondary} onClick={onOpenArmory}>
                      <span>Change Talk Key</span>
                    </PixelButton>
                  ) : null}
                </PixelFrame>
              ) : null}
              <div className="px-row-gap">
                {isDesktop && bridge.openSystemSettings ? (
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() =>
                      void bridge.openSystemSettings?.(
                        edgeStatus?.micPermission === PermissionState.Granted
                        && edgeStatus?.speechPermission === PermissionState.Denied
                          ? SystemSettingsPane.Speech
                          : SystemSettingsPane.Microphone,
                      )
                    }
                  >
                    <span>Open System Settings</span>
                  </PixelButton>
                ) : null}
                <PixelButton
                  variant={ButtonVariant.Primary}
                  disabled={!voiceAvailable || sampleBusy}
                  onClick={() => void handleHearSample()}
                >
                  <PixelIcon name={PixelIconName.Speaker} />
                  <span>{sampleBusy ? "Playing..." : "Hear sample"}</span>
                </PixelButton>
              </div>
              {!voiceAvailable ? (
                <div className="px-muted">
                  Voice sidecar is offline — text chat works normally, and you can preview voices once it is online.
                </div>
              ) : null}
            </div>
          ) : null}

          {step === 3 ? (
            <div className="px-sidebar-stack" data-testid="wizard-step-pair">
              <div className="px-muted">
                Pair your iPhone securely over Tailscale HTTPS. You can skip this and pair anytime from Settings or System.
              </div>
              {!canGeneratePairing ? (
                <div className="px-muted">
                  To show a pairing QR, connect Seraph to its Tailscale HTTPS address (<code>https://…ts.net</code>).
                </div>
              ) : (
                <div className="px-row-gap">
                  <PixelButton
                    variant={ButtonVariant.Primary}
                    disabled={stepBusy}
                    onClick={() => void handleGeneratePairingQr()}
                  >
                    <span>Generate iPhone QR</span>
                  </PixelButton>
                  {pairCode ? (
                    <PixelButton variant={ButtonVariant.Ghost} onClick={invalidatePairingSecret}>
                      <span>Hide QR</span>
                    </PixelButton>
                  ) : null}
                </div>
              )}
              {pairCode ? (
                <div className="px-editor-card" data-testid="wizard-pairing-qr">
                  <QrCodeSvg value={encodePairingUrl(pairCode)} size={180} label="iPhone Pairing QR Code" />
                  <div className="px-muted">
                    Scan with Seraph on your iPhone. Treat this QR like a password — it hides automatically if you leave this window.
                  </div>
                  <details>
                    <summary className="px-label" style={{ cursor: "pointer" }}>
                      Advanced: paste code manually
                    </summary>
                    <textarea
                      className="px-textarea"
                      readOnly
                      rows={3}
                      aria-label="Manual pairing JSON"
                      value={JSON.stringify(pairCode)}
                      onFocus={(e) => e.currentTarget.select()}
                    />
                  </details>
                </div>
              ) : null}
            </div>
          ) : null}

          <div className="px-row-between" style={{ marginTop: "1rem" }}>
            <div className="px-row-gap">
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => void markSetupDone()}>
                <span>Skip Setup</span>
              </PixelButton>
            </div>
            <div className="px-row-gap">
              {step > 0 ? (
                <PixelButton variant={ButtonVariant.Secondary} onClick={() => setStep((s) => s - 1)}>
                  <span>Back</span>
                </PixelButton>
              ) : null}
              {step < STEP_TITLES.length - 1 ? (
                <PixelButton variant={ButtonVariant.Primary} onClick={() => setStep((s) => s + 1)}>
                  <span>Next</span>
                </PixelButton>
              ) : (
                <PixelButton variant={ButtonVariant.Primary} onClick={() => void markSetupDone()}>
                  <span>Finish Setup</span>
                </PixelButton>
              )}
            </div>
          </div>
        </div>
      </PixelFrame>
    </div>
  );
}
