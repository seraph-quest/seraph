import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PIXEL_NAV_ICONS } from "../assets";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  CockpitOverlayMode,
  FrameVariant,
  MessageKind,
  PixelIconName,
  RpgView,
  SettingsSection,
  ThemeMode,
  type AttentionProjection,
  type EdgeRuntimeStatus,
  type MobilePairingSummary,
} from "../types";
import {
  SeraphVillageCanvas,
  VillageActivityKind,
  VillageCanvasVariant,
  VillageLandmarkId,
  VillageZoomMode,
} from "../village";
import {
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelTabs,
  VpnConnectivityBanner,
  type PixelTabItem,
} from "../components/primitives";
import { SetupWizardModal } from "../components/SetupWizardModal";
import { ArmoryView } from "./ArmoryView";
import { CodexView } from "./CodexView";
import { FloatingHudView } from "./FloatingHudView";
import { QuestLogView } from "./QuestLogView";
import { SanctumView, deriveCompanionState } from "./SanctumView";

const OVERLAY_MODE_STORAGE_KEY = "seraph.cockpit_overlay_mode";
const VILLAGE_ZOOM_STORAGE_KEY = "seraph.village_zoom_mode";

function isZoomMode(value: unknown): value is VillageZoomMode {
  return value === VillageZoomMode.Wide || value === VillageZoomMode.Cozy;
}

function readStoredZoomMode(): VillageZoomMode {
  if (typeof window === "undefined") {
    return VillageZoomMode.Wide;
  }
  try {
    const raw = window.localStorage.getItem(VILLAGE_ZOOM_STORAGE_KEY);
    return isZoomMode(raw) ? raw : VillageZoomMode.Wide;
  } catch {
    return VillageZoomMode.Wide;
  }
}

const OVERLAY_MODE_OPTIONS: ReadonlyArray<{ mode: CockpitOverlayMode; label: string; title: string }> = [
  { mode: CockpitOverlayMode.Zen, label: "Zen", title: "Full village view with command bar (Alt+Z)" },
  { mode: CockpitOverlayMode.Companion, label: "Companion", title: "Village alongside floating chat" },
  { mode: CockpitOverlayMode.DeepWork, label: "Deep Work", title: "Centered console over dimmed village" },
];

function isOverlayMode(value: unknown): value is CockpitOverlayMode {
  return (
    value === CockpitOverlayMode.Zen
    || value === CockpitOverlayMode.Companion
    || value === CockpitOverlayMode.DeepWork
  );
}

function readStoredOverlayMode(): CockpitOverlayMode {
  if (typeof window === "undefined") {
    return CockpitOverlayMode.Companion;
  }
  try {
    const raw = window.localStorage.getItem(OVERLAY_MODE_STORAGE_KEY);
    return isOverlayMode(raw) ? raw : CockpitOverlayMode.Companion;
  } catch {
    return CockpitOverlayMode.Companion;
  }
}

export function deriveVillageActivity(
  snapshot: ChatSnapshot,
  inboxUnreadCount: number,
): VillageActivityKind {
  for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
    const msg = snapshot.messages[i];
    if (msg.kind === MessageKind.Tool && msg.toolCard?.status === "running") {
      return /memory|codex|recall|dream|soul/i.test(msg.toolCard.toolName)
        ? VillageActivityKind.MemoryArchive
        : VillageActivityKind.ToolForge;
    }
  }
  if (inboxUnreadCount > 0) {
    return VillageActivityKind.CoachHearth;
  }
  return VillageActivityKind.None;
}

export interface SeraphPixelAppProps {
  bridge: SeraphHostBridge;
  mode?: "console" | "hud";
  initialView?: RpgView;
}

export function SeraphPixelApp({
  bridge,
  mode = "console",
  initialView = RpgView.Sanctum,
}: SeraphPixelAppProps) {
  const [snapshot, setSnapshot] = useState<ChatSnapshot>(() => bridge.getSnapshot());
  const [activeView, setActiveView] = useState<RpgView>(initialView);
  const [overlayMode, setOverlayMode] = useState<CockpitOverlayMode>(() => readStoredOverlayMode());
  const [zoomMode, setZoomMode] = useState<VillageZoomMode>(() => readStoredZoomMode());
  const lastNonZenModeRef = useRef<CockpitOverlayMode>(
    overlayMode === CockpitOverlayMode.Zen ? CockpitOverlayMode.Companion : overlayMode,
  );
  const [pendingApprovalsCount, setPendingApprovalsCount] = useState(0);
  const [focusComposerToken, setFocusComposerToken] = useState(0);
  const [worldCaption, setWorldCaption] = useState("");
  const overlayModeRef = useRef<CockpitOverlayMode>(overlayMode);
  overlayModeRef.current = overlayMode;
  const zoomModeRef = useRef<VillageZoomMode>(zoomMode);
  zoomModeRef.current = zoomMode;
  const [reconnectingVpn, setReconnectingVpn] = useState(false);
  const [inboxUnreadCount, setInboxUnreadCount] = useState(0);
  const [prefillDraft, setPrefillDraft] = useState<string | null>(null);
  const [highlightedInboxItemId, setHighlightedInboxItemId] = useState<string | null>(null);
  const [mobilePaired, setMobilePaired] = useState<boolean>(() =>
    Boolean(bridge.getMobilePairingStatus),
  );
  const [edgeStatus, setEdgeStatus] = useState<EdgeRuntimeStatus | null>(null);
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardDismissed, setWizardDismissed] = useState(false);
  const [hotkeyBannerDismissed, setHotkeyBannerDismissed] = useState(false);
  const [pendingPairingLink, setPendingPairingLink] = useState<{
    raw: string;
    summary: MobilePairingSummary;
  } | null>(null);
  const [pairingConfirmBusy, setPairingConfirmBusy] = useState(false);
  const [pairingConfirmError, setPairingConfirmError] = useState<string | null>(null);

  useEffect(() => {
    setSnapshot(bridge.getSnapshot());
    return bridge.subscribe(() => {
      setSnapshot(bridge.getSnapshot());
    });
  }, [bridge]);

  useEffect(() => {
    if (typeof document === "undefined") return;
    const cls = mode === "hud" ? "px-hud-document" : "px-console-document";
    document.documentElement.classList.add(cls);
    document.body.classList.add(cls);
    return () => {
      document.documentElement.classList.remove(cls);
      document.body.classList.remove(cls);
    };
  }, [mode]);

  const selectOverlayMode = useCallback((next: CockpitOverlayMode) => {
    overlayModeRef.current = next;
    setOverlayMode(next);
    if (next !== CockpitOverlayMode.Zen) {
      lastNonZenModeRef.current = next;
    } else {
      setActiveView(RpgView.Sanctum);
    }
    try {
      window.localStorage.setItem(OVERLAY_MODE_STORAGE_KEY, next);
    } catch {
      // Storage unavailable (private/restricted WebView).
    }
  }, []);

  const toggleZoomMode = useCallback(() => {
    const next = zoomModeRef.current === VillageZoomMode.Wide
      ? VillageZoomMode.Cozy
      : VillageZoomMode.Wide;
    zoomModeRef.current = next;
    setZoomMode(next);
    try {
      window.localStorage.setItem(VILLAGE_ZOOM_STORAGE_KEY, next);
    } catch {
      // Storage unavailable (private/restricted WebView).
    }
  }, []);

  const navigateToView = useCallback(
    (view: RpgView) => {
      setActiveView(view);
      if (view !== RpgView.Sanctum && overlayModeRef.current === CockpitOverlayMode.Zen) {
        selectOverlayMode(CockpitOverlayMode.DeepWork);
      }
    },
    [selectOverlayMode],
  );

  const handleFocusComposerConsumed = useCallback(() => {
    setFocusComposerToken(0);
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (mode === "hud" && event.key === "Escape") {
        void bridge.hideHud?.();
        return;
      }
      if (
        mode === "console"
        && event.altKey
        && !event.ctrlKey
        && !event.metaKey
        && (event.code === "KeyZ" || event.key === "z" || event.key === "Z")
      ) {
        const target = event.target as HTMLElement | null;
        const tag = target?.tagName?.toLowerCase();
        if (tag === "input" || tag === "textarea" || tag === "select" || target?.isContentEditable) {
          return;
        }
        event.preventDefault();
        selectOverlayMode(
          overlayModeRef.current === CockpitOverlayMode.Zen
            ? lastNonZenModeRef.current
            : CockpitOverlayMode.Zen,
        );
        return;
      }
      if (event.altKey) {
        if (event.key === "1") navigateToView(RpgView.Sanctum);
        else if (event.key === "2") navigateToView(RpgView.QuestLog);
        else if (event.key === "3") navigateToView(RpgView.Codex);
        else if (event.key === "4") navigateToView(RpgView.Armory);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    const unlistenNavigate = bridge.onNavigateView?.((view) => {
      navigateToView(view);
    });
    const unlistenActionButton = bridge.onActionButtonVoice?.(() => {
      navigateToView(RpgView.Sanctum);
    });
    const unlistenNotification = bridge.onNotificationClicked?.((deepLink) => {
      if (deepLink === "seraph://view/sanctum") {
        navigateToView(RpgView.Sanctum);
      } else if (deepLink === "seraph://view/quest-log" || deepLink === "seraph://view/inbox") {
        navigateToView(RpgView.QuestLog);
      } else if (deepLink === "seraph://view/codex") {
        navigateToView(RpgView.Codex);
      } else if (deepLink === "seraph://view/armory") {
        navigateToView(RpgView.Armory);
      } else {
        const match = /^seraph:\/\/inbox\/([A-Za-z0-9_-]{1,64})$/.exec(deepLink);
        if (match) {
          setHighlightedInboxItemId(match[1]);
          navigateToView(RpgView.QuestLog);
        }
      }
    });
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      unlistenNavigate?.();
      unlistenActionButton?.();
      unlistenNotification?.();
    };
  }, [bridge, mode, navigateToView, selectOverlayMode]);

  useEffect(() => {
    let cancelled = false;
    void isMobilePairingActive(bridge).then((paired) => {
      if (!cancelled) {
        setMobilePaired(paired);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [bridge]);

  useEffect(() => {
    if (mode !== "console" || !bridge.getEdgeStatus) return;
    let cancelled = false;
    const refreshEdge = () => {
      void bridge.getEdgeStatus?.().then(
        (status) => {
          if (cancelled || !status) return;
          setEdgeStatus(status);
        },
        () => {},
      );
    };
    refreshEdge();
    if (typeof window !== "undefined") {
      window.addEventListener("seraph:config-changed", refreshEdge);
    }
    return () => {
      cancelled = true;
      if (typeof window !== "undefined") {
        window.removeEventListener("seraph:config-changed", refreshEdge);
      }
    };
  }, [bridge, mode]);

  useEffect(() => {
    if (
      mode === "console"
      && !mobilePaired
      && !wizardDismissed
      && edgeStatus?.setupCompleted === false
    ) {
      setWizardOpen(true);
    }
  }, [edgeStatus?.setupCompleted, mobilePaired, mode, wizardDismissed]);

  useEffect(() => {
    if (mode !== "console" || !bridge.onPairingLink) return;
    return bridge.onPairingLink((rawLink) => {
      void (async () => {
        setPairingConfirmError(null);
        if (!bridge.previewMobilePairingInput) {
          setPendingPairingLink(null);
          setPairingConfirmError(
            "Cannot verify pairing link on this build; refusing to save without preview confirmation.",
          );
          return;
        }
        try {
          const summary = await bridge.previewMobilePairingInput(rawLink);
          if (summary?.origin) {
            setPendingPairingLink({ raw: rawLink, summary });
          }
        } catch (err) {
          setPairingConfirmError(
            err instanceof Error ? err.message : "Invalid pairing link.",
          );
        }
      })();
    });
  }, [bridge, mode]);

  const handleRequestPairingConfirm = async (rawLink: string) => {
    setPairingConfirmError(null);
    if (!bridge.previewMobilePairingInput) {
      setPendingPairingLink(null);
      setPairingConfirmError(
        "Cannot verify pairing link on this build; refusing to save without preview confirmation.",
      );
      return;
    }
    try {
      const summary = await bridge.previewMobilePairingInput(rawLink);
      setPendingPairingLink({ raw: rawLink, summary });
    } catch (err) {
      setPendingPairingLink(null);
      setPairingConfirmError(
        err instanceof Error ? err.message : "Invalid pairing link.",
      );
    }
  };

  useEffect(() => {
    if (!pendingPairingLink || typeof window === "undefined") return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !pairingConfirmBusy) {
        event.preventDefault();
        setPendingPairingLink(null);
        setPairingConfirmError(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [pendingPairingLink, pairingConfirmBusy]);

  const handleConfirmPairingLink = async () => {
    if (!pendingPairingLink || !bridge.saveMobilePairing) return;
    setPairingConfirmBusy(true);
    setPairingConfirmError(null);
    try {
      await bridge.saveMobilePairing(pendingPairingLink.raw);
      setPendingPairingLink(null);
      setMobilePaired(true);
    } catch (err) {
      setPairingConfirmError(
        err instanceof Error ? err.message : "Could not save pairing.",
      );
    } finally {
      setPairingConfirmBusy(false);
    }
  };

  useEffect(() => {
    if (mobilePaired || !snapshot.connected) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/guardian/inbox/attention?limit=20", {
          cache: "no-store",
        });
        if (!resp.ok || cancelled) return;
        const data = (await resp.json().catch(() => null)) as Partial<AttentionProjection> | null;
        if (cancelled || !data) return;
        const count =
          typeof data.unread_count === "number"
            ? data.unread_count
            : Array.isArray(data.items)
              ? data.items.length
              : 0;
        setInboxUnreadCount(count);
      } catch {
        // Silent background badge refresh.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, mobilePaired, snapshot.connected]);

  const tabs: ReadonlyArray<PixelTabItem<RpgView>> = useMemo(
    () => [
      {
        id: RpgView.Sanctum,
        label: "Sanctum",
        icon: <img src={PIXEL_NAV_ICONS.sanctum} alt="" width={16} height={16} className="px-sprite" />,
      },
      {
        id: RpgView.QuestLog,
        label: "Quest Log",
        icon: <img src={PIXEL_NAV_ICONS.questLog} alt="" width={16} height={16} className="px-sprite" />,
        badgeCount: inboxUnreadCount > 0 ? inboxUnreadCount : undefined,
      },
      {
        id: RpgView.Codex,
        label: "Memory",
        icon: <img src={PIXEL_NAV_ICONS.codex} alt="" width={16} height={16} className="px-sprite" />,
      },
      {
        id: RpgView.Armory,
        label: "Armory",
        icon: <img src={PIXEL_NAV_ICONS.armory} alt="" width={16} height={16} className="px-sprite" />,
      },
    ],
    [inboxUnreadCount],
  );

  const companionState = useMemo(() => deriveCompanionState(snapshot), [snapshot]);
  const villageActivity = useMemo(
    () => deriveVillageActivity(snapshot, inboxUnreadCount),
    [inboxUnreadCount, snapshot],
  );

  if (mode === "hud") {
    return (
      <div className="px-root px-root--hud">
        <FloatingHudView bridge={bridge} snapshot={snapshot} inboxUnreadCount={inboxUnreadCount} />
      </div>
    );
  }

  const nextTheme = snapshot.theme === ThemeMode.Paper ? ThemeMode.Night : ThemeMode.Paper;
  const showWorldScrim =
    activeView !== RpgView.Sanctum || overlayMode === CockpitOverlayMode.DeepWork;
  const passthroughMain =
    activeView === RpgView.Sanctum && overlayMode !== CockpitOverlayMode.DeepWork;

  return (
    <div
      className={`px-root px-shell px-shell--world px-shell--mode-${overlayMode}`}
      data-testid="seraph-pixel-app"
      data-overlay-mode={overlayMode}
      data-zoom-mode={zoomMode}
      data-view={activeView}
    >
      <div className="px-world-layer">
        <SeraphVillageCanvas
          variant={VillageCanvasVariant.Fullscreen}
          zoomMode={zoomMode}
          state={companionState}
          activityKind={villageActivity}
          theme={snapshot.theme}
          rms={snapshot.voiceRms}
          pendingApprovals={pendingApprovalsCount}
          showCaption={false}
          onCaptionChange={setWorldCaption}
          interactive={passthroughMain}
          allowClickToStroll={activeView === RpgView.Sanctum && overlayMode === CockpitOverlayMode.Zen}
          onSelectLandmark={(landmark) => {
            if (landmark.id === VillageLandmarkId.SanctumFountain) {
              setActiveView(RpgView.Sanctum);
              setFocusComposerToken((n) => n + 1);
              return;
            }
            navigateToView(landmark.targetView);
          }}
        />
      </div>

      {activeView === RpgView.Sanctum && worldCaption ? (
        <div
          className="px-village-caption px-village-caption-pill"
          data-testid="seraph-village-caption"
        >
          {worldCaption}
        </div>
      ) : null}

      {showWorldScrim ? <div className="px-world-scrim" aria-hidden="true" /> : null}

      <header className="px-topbar px-topbar--floating">
        <div className="px-brand">
          <span className="px-brand-wordmark">SERAPH</span>
          {!snapshot.runtimeStatus.ready ? (
            <button
              type="button"
              className="px-badge-btn"
              title="Open Armory to sign in or configure host"
              onClick={() => navigateToView(RpgView.Armory)}
            >
              <PixelBadge tone={BadgeTone.NeedsYou}>{snapshot.runtimeStatus.label}</PixelBadge>
            </button>
          ) : (
            <PixelBadge tone={BadgeTone.Ready}>{snapshot.runtimeStatus.label}</PixelBadge>
          )}
        </div>

        <PixelTabs tabs={tabs} active={activeView} onSelect={navigateToView} />

        <div className="px-topbar-actions">
          <div className="px-mode-switcher" role="group" aria-label="Overlay mode">
            {OVERLAY_MODE_OPTIONS.map((opt) => (
              <button
                key={opt.mode}
                type="button"
                className="px-mode-btn"
                title={opt.title}
                aria-pressed={overlayMode === opt.mode}
                data-testid={`overlay-mode-${opt.mode}`}
                onClick={() => selectOverlayMode(opt.mode)}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <PixelButton
            variant={ButtonVariant.Ghost}
            data-testid="village-zoom-toggle"
            aria-label={
              zoomMode === VillageZoomMode.Wide
                ? "Village zoom: Wide. Switch to Cozy close-up view"
                : "Village zoom: Cozy. Switch to Wide expanded glade view"
            }
            title={
              zoomMode === VillageZoomMode.Wide
                ? "Switch to Cozy close-up village view"
                : "Switch to Wide expanded glade village view"
            }
            onClick={toggleZoomMode}
          >
            <span>{zoomMode === VillageZoomMode.Wide ? "Wide" : "Cozy"}</span>
          </PixelButton>
          <PixelButton
            variant={ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(nextTheme)}
          >
            <span>{snapshot.theme === ThemeMode.Night ? "Sunlit" : "Starlight"}</span>
          </PixelButton>
          {bridge.openSettings ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              onClick={() => bridge.openSettings?.()}
            >
              <PixelIcon name={PixelIconName.Settings} />
              <span>Settings</span>
            </PixelButton>
          ) : null}
        </div>
      </header>

      <div className="px-shell-banners">
        <VpnConnectivityBanner
          vpnStatus={snapshot.vpnStatus}
          reconnecting={reconnectingVpn}
          onReconnect={() => {
            setReconnectingVpn(true);
            void Promise.allSettled([
              bridge.refreshVpnConnectivity?.(),
              bridge.refreshRuntimeStatus(),
            ]).finally(() => {
              setReconnectingVpn(false);
            });
          }}
          onOpenArmory={() => navigateToView(RpgView.Armory)}
        />

        {pairingConfirmError && !pendingPairingLink ? (
          <PixelFrame variant={FrameVariant.Alert} className="px-card" data-testid="pairing-link-error-banner">
            <div className="px-row-between">
              <span className="px-muted" role="alert">{pairingConfirmError}</span>
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => setPairingConfirmError(null)}>
                <span>Dismiss</span>
              </PixelButton>
            </div>
          </PixelFrame>
        ) : null}

        {edgeStatus?.hotkeyError && !hotkeyBannerDismissed ? (
          <PixelFrame variant={FrameVariant.Alert} className="px-card" data-testid="hotkey-conflict-banner">
            <div className="px-row-between">
              <span className="px-muted">{edgeStatus.hotkeyError}</span>
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  onClick={() => navigateToView(RpgView.Armory)}
                >
                  <span>Change Talk Key</span>
                </PixelButton>
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => setHotkeyBannerDismissed(true)}
                >
                  <span>Dismiss</span>
                </PixelButton>
              </div>
            </div>
          </PixelFrame>
        ) : null}
      </div>

      <main className={`px-main${passthroughMain ? " px-main--passthrough" : ""}`}>
        <div
          className={
            activeView === RpgView.Sanctum
              ? `px-main-inner px-main-inner--sanctum px-main-inner--${overlayMode}`
              : "px-main-inner"
          }
        >
          {activeView === RpgView.Sanctum ? (
            <SanctumView
              bridge={bridge}
              snapshot={snapshot}
              overlayMode={overlayMode}
              focusComposerToken={focusComposerToken}
              onFocusComposerConsumed={handleFocusComposerConsumed}
              onRequestOverlayMode={selectOverlayMode}
              onPendingApprovalsChange={setPendingApprovalsCount}
              onOpenArmory={() => navigateToView(RpgView.Armory)}
              prefillDraft={prefillDraft}
              onPrefillConsumed={() => setPrefillDraft(null)}
            />
          ) : null}
          {activeView === RpgView.QuestLog ? (
            <QuestLogView
              bridge={bridge}
              highlightedInboxItemId={highlightedInboxItemId}
              onUnreadCountChange={setInboxUnreadCount}
              onDiscussInSanctum={(prompt) => {
                setPrefillDraft(prompt);
                setActiveView(RpgView.Sanctum);
              }}
              onOpenSanctum={() => setActiveView(RpgView.Sanctum)}
              onStartCheckInInSanctum={async (prompt, options) => {
                if (bridge.sendConfirmedMessage) {
                  const ok = await bridge.sendConfirmedMessage(prompt);
                  if (ok && !options?.stayOnView) {
                    setActiveView(RpgView.Sanctum);
                  }
                  return ok;
                }
                await bridge.sendMessage(prompt);
                if (bridge.getSnapshot().voiceError) {
                  return false;
                }
                if (!options?.stayOnView) {
                  setActiveView(RpgView.Sanctum);
                }
                return true;
              }}
            />
          ) : null}
          {activeView === RpgView.Codex ? <CodexView bridge={bridge} /> : null}
          {activeView === RpgView.Armory ? (
            <ArmoryView
              bridge={bridge}
              currentTheme={snapshot.theme}
              onRunSetupWizard={() => setWizardOpen(true)}
              onScannedPairingInput={handleRequestPairingConfirm}
            />
          ) : null}
        </div>
      </main>

      <SetupWizardModal
        bridge={bridge}
        snapshot={snapshot}
        edgeStatus={edgeStatus}
        open={wizardOpen}
        onClose={() => {
          setWizardOpen(false);
          setWizardDismissed(true);
        }}
        onCompleted={(nextStatus) => {
          if (nextStatus) setEdgeStatus(nextStatus);
          setWizardDismissed(true);
        }}
        onOpenModelSettings={() => {
          setWizardOpen(false);
          setWizardDismissed(true);
          bridge.openSettings?.(SettingsSection.Model);
        }}
        onOpenArmory={() => {
          setWizardOpen(false);
          setWizardDismissed(true);
          setActiveView(RpgView.Armory);
        }}
      />

      {pendingPairingLink ? (
        <div
          className="px-drawer-backdrop"
          data-testid="pairing-link-confirm-modal"
          onClick={(event) => {
            if (event.target === event.currentTarget && !pairingConfirmBusy) {
              setPendingPairingLink(null);
              setPairingConfirmError(null);
            }
          }}
        >
          <PixelFrame
            variant={FrameVariant.Gold}
            className="px-card"
            role="dialog"
            aria-modal="true"
            aria-label="Confirm iPhone Pairing"
          >
            <h2 className="px-title">Pair with {pendingPairingLink.summary.origin}?</h2>
            <div className="px-muted">
              Only confirm if you just scanned this QR code from your own Seraph computer.
            </div>
            {pairingConfirmError ? (
              <div className="px-muted" role="alert">{pairingConfirmError}</div>
            ) : null}
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={pairingConfirmBusy}
                onClick={() => void handleConfirmPairingLink()}
              >
                <span>{pairingConfirmBusy ? "Pairing..." : "Confirm Pairing"}</span>
              </PixelButton>
              <PixelButton
                variant={ButtonVariant.Ghost}
                disabled={pairingConfirmBusy}
                onClick={() => {
                  setPendingPairingLink(null);
                  setPairingConfirmError(null);
                }}
              >
                <span>Cancel</span>
              </PixelButton>
            </div>
          </PixelFrame>
        </div>
      ) : null}
    </div>
  );
}
